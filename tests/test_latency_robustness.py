"""Tests for the latency / exactly-once / crash-recovery patches.

Each test pins one claim from the optimisation report:

  * signal_message sends the 👀 reaction and the thinking draft
    concurrently (draft lands one round trip sooner);
  * the heartbeat write skips fsync, durable writes still fsync;
  * the final send for a key is exactly-once across concurrent
    and later workers (claim / finish / release);
  * the ack TTL and the first retry delay are env-tunable with
    safe fallbacks, and an ack keeper + short TTL turns a
    30-minute stall into a ~minute re-wake;
  * the hook needs no extra interpreter for the count, and an
    optional watch window wakes within a poll interval.
"""
import json
import multiprocessing
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "poller"))
sys.path.insert(0, os.path.join(REPO, "bin"))
import bridge_common  # noqa: E402
import poller  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402

OWNER = 12345


# ---------------------------------------------------------------
# signal_message: reaction and draft overlap
# ---------------------------------------------------------------
class TestSignalOverlap(unittest.TestCase):
    def test_reaction_and_draft_run_concurrently(self):
        delay = 0.3
        spans = {}

        def fake_call(method, params=None, timeout=30, finalizes=None):
            start = time.monotonic()
            time.sleep(delay)
            spans[method] = (start, time.monotonic())
            return {"ok": True, "result": {}}

        with tempfile.TemporaryDirectory() as rt:
            with mock.patch.object(telegram, "call", fake_call), \
                    mock.patch.object(poller, "start_detached",
                                      return_value=None), \
                    mock.patch.object(poller.threading, "Thread",
                                      wraps=threading.Thread):
                # Neutralise the animator thread the draft path
                # starts: it is not under test here.
                with mock.patch.object(poller, "_animate_thinking",
                                       lambda *a, **k: None):
                    t0 = time.monotonic()
                    poller.signal_message(
                        OWNER, 7, rt, os.path.join(rt, "p.log"),
                        with_placeholder=True)
                    total = time.monotonic() - t0
        self.assertIn("setMessageReaction", spans)
        self.assertIn("sendRichMessageDraft", spans)
        # Sequential would be >= 2 * delay. Overlapped is ~1 *.
        self.assertLess(total, 1.6 * delay,
                        "reaction and draft ran back to back")
        r0, r1 = spans["setMessageReaction"]
        d0, d1 = spans["sendRichMessageDraft"]
        self.assertLess(max(r0, d0), min(r1, d1),
                        "the two calls did not overlap in time")

    def test_reaction_failure_does_not_block_draft(self):
        calls = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            calls.append(method)
            if method == "setMessageReaction":
                raise RuntimeError("boom")
            return {"ok": True, "result": {}}

        with tempfile.TemporaryDirectory() as rt:
            with mock.patch.object(telegram, "call", fake_call), \
                    mock.patch.object(poller, "start_detached",
                                      return_value=None), \
                    mock.patch.object(poller, "_animate_thinking",
                                      lambda *a, **k: None):
                poller.signal_message(
                    OWNER, 8, rt, os.path.join(rt, "p.log"),
                    with_placeholder=True)
        self.assertIn("sendRichMessageDraft", calls)

    def test_plain_signal_still_sends_reaction(self):
        calls = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            calls.append(method)
            return {"ok": True, "result": {}}

        with tempfile.TemporaryDirectory() as rt:
            with mock.patch.object(telegram, "call", fake_call), \
                    mock.patch.object(poller, "start_detached",
                                      return_value=None):
                poller.signal_message(
                    OWNER, 9, rt, os.path.join(rt, "p.log"),
                    with_placeholder=False)
        self.assertEqual(calls, ["setMessageReaction"])


# ---------------------------------------------------------------
# fsync policy
# ---------------------------------------------------------------
class TestDurability(unittest.TestCase):
    def test_default_is_durable(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(bridge_common.os, "fsync") as fs:
                bridge_common.atomic_write_json(
                    os.path.join(d, "x.json"), {"a": 1})
            self.assertEqual(fs.call_count, 1)

    def test_non_durable_skips_fsync_but_stays_atomic(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "x.json")
            with mock.patch.object(bridge_common.os, "fsync") as fs:
                bridge_common.atomic_write_json(path, {"a": 1},
                                                durable=False)
            self.assertEqual(fs.call_count, 0)
            with open(path) as f:
                self.assertEqual(json.load(f), {"a": 1})
            self.assertEqual(os.listdir(d), ["x.json"])

    def test_heartbeat_write_is_non_durable(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(bridge_common.os, "fsync") as fs:
                poller.write_heartbeat(os.path.join(d, "hb.json"),
                                       {"beat_at": 1.0, "pid": 1})
            self.assertEqual(fs.call_count, 0)

    def test_offset_save_stays_durable(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(bridge_common.os, "fsync") as fs:
                poller.save_offset(os.path.join(d, "state.json"), 5,
                                   os.path.join(d, "p.log"))
            self.assertGreaterEqual(fs.call_count, 1)


# ---------------------------------------------------------------
# exactly-once final send
# ---------------------------------------------------------------
def _race_claim(args):
    runtime, key, barrier_path = args
    # crude start barrier: spin until the file exists
    while not os.path.exists(barrier_path):
        time.sleep(0.001)
    return bridge_common.claim_final_send(runtime, key)


class TestFinalSendClaim(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rt = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_first_claim_ok_second_in_flight(self):
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "ok")
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "in_flight")

    def test_in_flight_claim_expires(self):
        t0 = 1000.0
        self.assertEqual(bridge_common.claim_final_send(
            self.rt, "1:2", now=t0), "ok")
        self.assertEqual(bridge_common.claim_final_send(
            self.rt, "1:2", now=t0 + 10), "in_flight")
        # the worker that held it was killed: retry after the TTL
        self.assertEqual(bridge_common.claim_final_send(
            self.rt, "1:2",
            now=t0 + bridge_common.FINAL_SEND_CLAIM_TTL_SECS + 1), "ok")

    def test_sent_is_permanent(self):
        bridge_common.claim_final_send(self.rt, "1:2", now=0)
        bridge_common.finish_final_send(self.rt, "1:2", now=1)
        self.assertEqual(bridge_common.claim_final_send(
            self.rt, "1:2", now=10 ** 6), "sent")

    def test_release_unblocks_the_retry(self):
        bridge_common.claim_final_send(self.rt, "1:2")
        bridge_common.release_final_send(self.rt, "1:2")
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "ok")

    def test_handled_key_is_refused(self):
        with open(os.path.join(self.rt, "handled.txt"), "w") as f:
            f.write("1:2\n")
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "handled")

    def test_other_keys_are_independent(self):
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "ok")
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:3"), "ok")

    def test_corrupt_state_file_fails_open(self):
        with open(os.path.join(self.rt, "final-send.json"), "w") as f:
            f.write("{not json")
        self.assertEqual(
            bridge_common.claim_final_send(self.rt, "1:2"), "ok")

    def test_history_is_bounded(self):
        for i in range(bridge_common.FINAL_SEND_KEEP + 50):
            bridge_common.claim_final_send(self.rt, "1:%d" % i, now=i)
            bridge_common.finish_final_send(self.rt, "1:%d" % i, now=i)
        with open(os.path.join(self.rt, "final-send.json")) as f:
            self.assertLessEqual(len(json.load(f)),
                                 bridge_common.FINAL_SEND_KEEP + 1)

    def test_concurrent_processes_exactly_one_wins(self):
        barrier = os.path.join(self.rt, "go")
        n = 8
        with multiprocessing.get_context("fork").Pool(n) as pool:
            jobs = [(self.rt, "9:9", barrier)] * n
            res = pool.map_async(_race_claim, jobs)
            time.sleep(0.3)
            open(barrier, "w").close()
            verdicts = res.get(timeout=30)
        self.assertEqual(verdicts.count("ok"), 1, verdicts)
        self.assertEqual(verdicts.count("in_flight"), n - 1, verdicts)


class TestSendRichExactlyOnce(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ,
                                   {"BRIDGE_DIR": self.tmp.name})
        self.env.start()
        self.tok = mock.patch.object(telegram, "get_token",
                                     return_value="TESTTOKEN")
        self.tok.start()

    def tearDown(self):
        self.tok.stop()
        self.env.stop()
        self.tmp.cleanup()

    def test_second_final_send_is_suppressed(self):
        calls = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            calls.append(method)
            return {"ok": True, "result": {"message_id": 99}}

        with mock.patch.object(telegram, "call", fake_call):
            first = telegram.send_rich(OWNER, "<p>hi</p>", reply_to=5,
                                       draft_id=5)
            second = telegram.send_rich(OWNER, "<p>hi</p>", reply_to=5,
                                        draft_id=5)
        self.assertEqual(calls, ["sendRichMessage"])
        self.assertNotIn("duplicate_suppressed", first["result"])
        self.assertTrue(second["result"]["duplicate_suppressed"])
        self.assertEqual(second["result"]["reason"], "sent")

    def test_failed_send_releases_claim_so_retry_works(self):
        attempts = []

        def flaky(method, params=None, timeout=30, finalizes=None):
            attempts.append(method)
            if len(attempts) == 1:
                raise RuntimeError("network down")
            return {"ok": True, "result": {"message_id": 1}}

        with mock.patch.object(telegram, "call", flaky):
            with self.assertRaises(RuntimeError):
                telegram.send_rich(OWNER, "<p>x</p>", draft_id=6)
            again = telegram.send_rich(OWNER, "<p>x</p>", draft_id=6)
        self.assertEqual(len(attempts), 2)
        self.assertNotIn("duplicate_suppressed", again["result"])

    def test_send_without_draft_id_is_never_guarded(self):
        calls = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            calls.append(method)
            return {"ok": True, "result": {}}

        with mock.patch.object(telegram, "call", fake_call):
            telegram.send_rich(OWNER, "<p>a</p>")
            telegram.send_rich(OWNER, "<p>a</p>")
        self.assertEqual(len(calls), 2)

    def test_reply_by_second_worker_sends_nothing_and_marks_handled(self):
        sent = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            sent.append(method)
            return {"ok": True, "result": {"message_id": 1}}

        handled = os.path.join(self.tmp.name, "handled.txt")
        with mock.patch.dict(os.environ,
                             {"TELEGRAM_HANDLED_FILE": handled}):
            with mock.patch.object(telegram, "call", fake_call):
                a = telegram.reply("%d:11" % OWNER, "<p>one</p>")
                # a second worker, woken by a late redelivery:
                with open(handled, "w"):
                    pass  # the first worker's handled mark is lost
                b = telegram.reply("%d:11" % OWNER, "<p>one</p>")
        self.assertEqual(sent.count("sendRichMessage"), 1)
        self.assertTrue(a["sent"])
        self.assertFalse(b["sent"])
        self.assertEqual(b["duplicate"], "sent")
        self.assertTrue(b["handled"])
        with open(handled) as f:
            self.assertIn("%d:11" % OWNER, f.read().split())

    def test_claim_store_failure_fails_open(self):
        calls = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            calls.append(method)
            return {"ok": True, "result": {}}

        with mock.patch.object(bridge_common, "claim_final_send",
                               side_effect=OSError("disk")), \
                mock.patch.object(telegram, "call", fake_call):
            telegram.send_rich(OWNER, "<p>x</p>", draft_id=3)
        self.assertEqual(calls, ["sendRichMessage"])


# ---------------------------------------------------------------
# crash-recovery tunables + ack keeper
# ---------------------------------------------------------------
class TestTunables(unittest.TestCase):
    def test_env_secs_parsing(self):
        f = bridge_common._env_secs
        with mock.patch.dict(os.environ, {"X_T": "75"}):
            self.assertEqual(f("X_T", 1800, 30), 75.0)
        with mock.patch.dict(os.environ, {"X_T": "abc"}):
            self.assertEqual(f("X_T", 1800, 30), 1800)
        with mock.patch.dict(os.environ, {"X_T": "5"}):
            self.assertEqual(f("X_T", 1800, 30), 1800)  # below floor
        with mock.patch.dict(os.environ, {"X_T": "nan"}):
            self.assertEqual(f("X_T", 1800, 30), 1800)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("X_T", None)
            self.assertEqual(f("X_T", 1800, 30), 1800)

    def test_defaults_are_unchanged(self):
        # Without the env vars nothing changes for existing installs.
        self.assertEqual(bridge_common.ACK_TTL_SECS, 1800)
        self.assertEqual(scan_inbox.DEFAULT_RETRY_AFTER, 600)


def _msg(update_id, when):
    return {"update_id": update_id, "received_at": when,
            "message": {"message_id": update_id, "date": int(when),
                        "from": {"id": OWNER, "is_bot": False},
                        "chat": {"id": OWNER, "type": "private"},
                        "text": "hi %d" % update_id}}


class TestCrashRecovery(unittest.TestCase):
    """A turn is woken and acked, then the server is replaced (the
    ack keeper, if any, dies with it). How long after the LAST ack
    does the scan re-wake the message? A mocked clock makes this
    deterministic."""

    def _recovery_delay(self, ttl, keeper_period=None, crash_after=60):
        with tempfile.TemporaryDirectory() as d:
            clock = [1_800_000_000.0]
            t0 = clock[0]
            with open(os.path.join(d, "inbox.jsonl"), "w") as f:
                f.write(json.dumps(_msg(1, t0 - 1)) + "\n")
            open(os.path.join(d, "handled.txt"), "w").close()
            ack_path = os.path.join(d, "handled.txt.ack")
            key = "%d:1" % OWNER

            def scan_at(t):
                clock[0] = t
                with mock.patch("time.time", lambda: clock[0]), \
                        mock.patch.object(bridge_common,
                                          "ACK_TTL_SECS", ttl):
                    payload, _ = scan_inbox.scan(
                        os.path.join(d, "inbox.jsonl"),
                        os.path.join(d, "seen.json"),
                        os.path.join(d, "pending.json"),
                        os.path.join(d, "handled.txt"), OWNER,
                        ack_path=ack_path,
                        settings_path=os.path.join(d, "settings.json"),
                        retry_after=600)
                return payload

            self.assertEqual(len(scan_at(t0)["new_messages"]), 1)
            last_ack = t0 + 2                      # turn_begin
            bridge_common.append_ack(ack_path, key, now=last_ack)
            if keeper_period:                      # keeper re-acks...
                t = last_ack
                while t + keeper_period <= t0 + crash_after:
                    t += keeper_period
                    bridge_common.append_ack(ack_path, key, now=t)
                last_ack = t                       # ...until the crash
            # the server is replaced here; the hook keeps scanning
            t = last_ack
            while t < last_ack + 4000:
                t += 5
                if scan_at(t)["new_messages"]:
                    return t - last_ack
            return None

    def test_default_ttl_stalls_for_half_an_hour(self):
        delay = self._recovery_delay(ttl=1800)
        self.assertIsNotNone(delay)
        self.assertGreaterEqual(delay, 1795)

    def test_short_ttl_with_keeper_recovers_in_about_a_minute(self):
        delay = self._recovery_delay(ttl=75, keeper_period=20)
        self.assertIsNotNone(delay)
        self.assertGreaterEqual(delay, 70)
        self.assertLessEqual(delay, 80)

    def test_keeper_keeps_a_live_worker_from_being_re_woken(self):
        # While the machine lives the keeper re-acks every 20 s, so
        # a 75 s TTL never lapses: no re-wake during a 10 minute turn.
        with tempfile.TemporaryDirectory() as d:
            clock = [1_800_000_000.0]
            t0 = clock[0]
            with open(os.path.join(d, "inbox.jsonl"), "w") as f:
                f.write(json.dumps(_msg(1, t0 - 1)) + "\n")
            open(os.path.join(d, "handled.txt"), "w").close()
            ack_path = os.path.join(d, "handled.txt.ack")
            key = "%d:1" % OWNER
            wakes = 0
            t = t0
            while t < t0 + 600:
                clock[0] = t
                if int(t - t0) % 20 == 0 and t > t0:
                    bridge_common.append_ack(ack_path, key, now=t)
                elif t == t0 + 0:
                    pass
                with mock.patch("time.time", lambda: clock[0]), \
                        mock.patch.object(bridge_common,
                                          "ACK_TTL_SECS", 75):
                    payload, _ = scan_inbox.scan(
                        os.path.join(d, "inbox.jsonl"),
                        os.path.join(d, "seen.json"),
                        os.path.join(d, "pending.json"),
                        os.path.join(d, "handled.txt"), OWNER,
                        ack_path=ack_path,
                        settings_path=os.path.join(d, "settings.json"),
                        retry_after=600)
                wakes += len(payload["new_messages"])
                if t == t0:
                    bridge_common.append_ack(ack_path, key, now=t0 + 1)
                t += 5
            self.assertEqual(wakes, 1, "live worker was re-woken")


class TestAckKeeper(unittest.TestCase):
    def test_keeper_refreshes_then_stops_when_handled(self):
        with tempfile.TemporaryDirectory() as rt:
            handled = os.path.join(rt, "handled.txt")
            ack = handled + ".ack"
            open(handled, "w").close()
            proc = subprocess.Popen(
                [sys.executable,
                 os.path.join(REPO, "poller", "ack_keeper.py"),
                 "--runtime-dir", rt, "--ack-file", ack,
                 "--handled-file", handled, "--interval", "0.5",
                 "--", "%d:42" % OWNER],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.time() + 10
                first = None
                while time.time() < deadline:
                    acks = bridge_common.load_acks(ack)
                    if acks:
                        first = acks["%d:42" % OWNER]
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(first, "keeper never acked")
                later = first
                while time.time() < deadline:
                    later = bridge_common.load_acks(ack)["%d:42" % OWNER]
                    if later > first:
                        break
                    time.sleep(0.1)
                self.assertGreater(later, first, "ack not refreshed")
                bridge_common.append_handled(handled, "%d:42" % OWNER)
                self.assertEqual(proc.wait(timeout=10), 0)
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_second_keeper_for_same_key_exits_at_once(self):
        with tempfile.TemporaryDirectory() as rt:
            handled = os.path.join(rt, "handled.txt")
            open(handled, "w").close()
            args = [sys.executable,
                    os.path.join(REPO, "poller", "ack_keeper.py"),
                    "--runtime-dir", rt, "--ack-file", handled + ".ack",
                    "--handled-file", handled, "--interval", "0.5",
                    "--", "%d:43" % OWNER]
            first = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL)
            try:
                time.sleep(0.6)
                second = subprocess.run(args, timeout=10,
                                        capture_output=True)
                self.assertEqual(second.returncode, 0)
                self.assertIsNone(first.poll(), "first keeper died")
            finally:
                first.kill()

    def test_keeper_is_opt_in(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("BRIDGE_ACK_KEEPER", None)
            with mock.patch.object(telegram.subprocess, "Popen") as po:
                self.assertIsNone(telegram.start_ack_keeper("1:2"))
            po.assert_not_called()


# ---------------------------------------------------------------
# hook: count line + watch window
# ---------------------------------------------------------------
FAKE_RUNTIME = """\
log() { echo "LOG $1 $2" >> "$HOOK_EVENTS"; }
silent() { echo "SILENT $1" >> "$HOOK_EVENTS"; }
wake() {
  echo "WAKE $1" >> "$HOOK_EVENTS"
  printf '%s %s\\n' "$(date +%s.%N)" "$2" >> "$HOOK_WAKES"
}
"""

STUB_POLLER = """\
import fcntl, json, os, sys, time
args = sys.argv[1:]
rt = args[args.index('--runtime-dir') + 1]
lock = open(os.path.join(rt, 'poller.lock'), 'a')
fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
while True:
    with open(os.path.join(rt, 'poller-state.json'), 'w') as f:
        json.dump({'beat_at': time.time(), 'pid': os.getpid()}, f)
    time.sleep(1)
"""


class HookCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.bridge = os.path.join(self.tmp.name, "bridge")
        shutil.copytree(REPO, self.bridge, ignore=shutil.ignore_patterns(
            "tests", "__pycache__", "runtime", ".git", "bench"))
        self.rt = os.path.join(self.bridge, "runtime")
        os.makedirs(self.rt)
        with open(os.path.join(self.bridge, "poller", "poller.py"),
                  "w") as f:
            f.write(STUB_POLLER)
        with open(os.path.join(self.rt, "config.json"), "w") as f:
            json.dump({"chat_id": OWNER}, f)
        open(os.path.join(self.rt, "inbox.jsonl"), "w").close()
        open(os.path.join(self.rt, "handled.txt"), "w").close()
        self.events = os.path.join(self.tmp.name, "events.log")
        self.wakes = os.path.join(self.tmp.name, "wakes.log")
        fr = os.path.join(self.tmp.name, "runtime.sh")
        with open(fr, "w") as f:
            f.write(FAKE_RUNTIME)
        self.env = dict(os.environ, HATCH_HOOK_RUNTIME=fr,
                        HOOK_EVENTS=self.events, HOOK_WAKES=self.wakes,
                        BRIDGE_DIR=self.rt, BRIDGE_ROOT=self.bridge,
                        HOME=self.tmp.name)
        self.hook = os.path.join(self.bridge, "poller", "hook-script.sh")
        # first run starts the stub poller; let it beat
        subprocess.run(["bash", self.hook], env=self.env,
                       capture_output=True, timeout=30)
        time.sleep(1.5)

    def tearDown(self):
        pid_file = os.path.join(self.rt, "poller-state.json")
        try:
            with open(pid_file) as f:
                os.kill(json.load(f)["pid"], 9)
        except Exception:  # noqa: BLE001
            pass
        self.tmp.cleanup()

    def append(self, update_id):
        with open(os.path.join(self.rt, "inbox.jsonl"), "a") as f:
            f.write(json.dumps(_msg(update_id, time.time()),
                               ensure_ascii=False) + "\n")


class TestHookCountAndWake(HookCase):
    def test_idle_run_is_silent(self):
        subprocess.run(["bash", self.hook], env=self.env,
                       capture_output=True, timeout=30)
        with open(self.events) as f:
            text = f.read()
        self.assertIn("SILENT no new Telegram messages", text)
        self.assertNotIn("WAKE", text)

    def test_message_wakes_with_full_payload_and_no_count_line(self):
        self.append(1)
        subprocess.run(["bash", self.hook], env=self.env,
                       capture_output=True, timeout=30)
        with open(self.wakes) as f:
            line = f.read().strip()
        payload = json.loads(line.split(" ", 1)[1])
        self.assertEqual(len(payload["new_messages"]), 1)
        self.assertNotIn("COUNT", line)

    def _parse_scan(self, raw):
        with open(self.hook) as fh:
            src = fh.read()
        start = src.index("parse_scan() {")
        end = src.index("\n}\n", start) + 3
        script = (src[start:end]
                  + '\nSCAN_RAW="$1"; parse_scan\n'
                    'echo "$COUNT"; echo "$SCAN"\n')
        out = subprocess.run(["bash", "-c", script, "x", raw],
                             capture_output=True, text=True)
        count, _, payload = out.stdout.partition("\n")
        return count, payload.strip(), out.stderr

    def test_parse_scan_counts_new_and_dropped(self):
        count, payload, err = self._parse_scan(
            'COUNT 3\n{"new_messages": [], "dropped": [1]}')
        self.assertEqual(count, "3", err)
        self.assertEqual(json.loads(payload)["dropped"], [1])

    def test_parse_scan_legacy_output_falls_back_to_python(self):
        count, payload, err = self._parse_scan(
            '{"new_messages": [1, 2], "dropped": [3]}')
        self.assertEqual(count, "3", err)

    def test_parse_scan_garbage_count_wakes(self):
        count, _, _ = self._parse_scan('COUNT x7\n{"new_messages": []}')
        self.assertEqual(count, "1")

    def test_scan_print_count_flag(self):
        self.append(1)
        self.append(2)
        out = subprocess.run(
            [sys.executable,
             os.path.join(self.bridge, "poller", "scan_inbox.py"),
             "--inbox", os.path.join(self.rt, "inbox.jsonl"),
             "--seen", os.path.join(self.rt, "seen.json"),
             "--pending", os.path.join(self.rt, "pending.json"),
             "--handled", os.path.join(self.rt, "handled.txt"),
             "--chat-id", str(OWNER), "--print-count"],
            capture_output=True, text=True, timeout=30)
        first, rest = out.stdout.split("\n", 1)
        self.assertEqual(first, "COUNT 2")
        self.assertEqual(len(json.loads(rest)["new_messages"]), 2)


class TestHookWatchWindow(HookCase):
    def test_watch_off_by_default_returns_immediately(self):
        t0 = time.monotonic()
        subprocess.run(["bash", self.hook], env=self.env,
                       capture_output=True, timeout=30)
        self.assertLess(time.monotonic() - t0, 1.5)

    def test_watch_wakes_within_poll_interval_of_the_inbox_write(self):
        env = dict(self.env, BRIDGE_HOOK_WATCH_SECS="6",
                   BRIDGE_HOOK_WATCH_POLL="0.1")
        proc = subprocess.Popen(["bash", self.hook], env=env,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            time.sleep(1.5)  # hook is now inside its watch window
            self.assertIsNone(proc.poll(), "hook did not stay alive")
            t_write = time.time()
            self.append(1)
            proc.wait(timeout=10)
            with open(self.wakes) as f:
                woke_at = float(f.read().split(" ", 1)[0])
        finally:
            if proc.poll() is None:
                proc.kill()
        delay = woke_at - t_write
        self.assertGreaterEqual(delay, 0)
        self.assertLess(delay, 0.8, "wake took %.2fs" % delay)

    def test_watch_window_ends_silently_without_messages(self):
        env = dict(self.env, BRIDGE_HOOK_WATCH_SECS="1.2")
        t0 = time.monotonic()
        subprocess.run(["bash", self.hook], env=env,
                       capture_output=True, timeout=30)
        took = time.monotonic() - t0
        self.assertGreaterEqual(took, 1.1)
        self.assertLess(took, 2.5)
        with open(self.events) as f:
            self.assertIn("SILENT no new Telegram messages", f.read())

    def test_garbage_watch_values_fall_back_to_off(self):
        for bad in ("abc", "1.2.3", "-5", "999", ""):
            env = dict(self.env, BRIDGE_HOOK_WATCH_SECS=bad)
            t0 = time.monotonic()
            subprocess.run(["bash", self.hook], env=env,
                           capture_output=True, timeout=30)
            self.assertLess(time.monotonic() - t0, 2.0, bad)

    def test_dry_run_never_watches(self):
        env = dict(self.env, BRIDGE_HOOK_WATCH_SECS="5",
                   HATCH_HOOK_DRY_RUN="1")
        t0 = time.monotonic()
        subprocess.run(["bash", self.hook], env=env,
                       capture_output=True, timeout=30)
        self.assertLess(time.monotonic() - t0, 2.0)

    def test_message_appended_during_the_first_scan_is_not_missed(self):
        # The poller can append while the hook's first scan is still
        # running. The watch window must compare against the inbox
        # signature taken BEFORE that scan, or the append is absorbed
        # and missed until the next tick (a whole-tick stall).
        poller_dir = os.path.join(self.bridge, "poller")
        os.rename(os.path.join(poller_dir, "scan_inbox.py"),
                  os.path.join(poller_dir, "scan_inbox_real.py"))
        with open(os.path.join(poller_dir, "scan_inbox.py"), "w") as f:
            f.write("import sys, time\n"
                    "import scan_inbox_real\n"
                    "rc = scan_inbox_real.main()\n"
                    "sys.stdout.flush()\n"
                    "time.sleep(0.8)\n"
                    "sys.exit(rc)\n")
        env = dict(self.env, BRIDGE_HOOK_WATCH_SECS="6")
        t0 = time.monotonic()
        proc = subprocess.Popen(["bash", self.hook], env=env,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        try:
            time.sleep(0.55)   # after the real scan read the inbox,
            self.append(1)     # before the wrapper's sleep ends
            proc.wait(timeout=15)
        finally:
            if proc.poll() is None:
                proc.kill()
        took = time.monotonic() - t0
        self.assertTrue(os.path.exists(self.wakes), "message missed")
        self.assertLess(took, 3.5, "wake waited %.1fs" % took)

    def test_message_already_present_wakes_without_waiting(self):
        self.append(1)
        env = dict(self.env, BRIDGE_HOOK_WATCH_SECS="6")
        t0 = time.monotonic()
        subprocess.run(["bash", self.hook], env=env,
                       capture_output=True, timeout=30)
        self.assertLess(time.monotonic() - t0, 2.0)
        self.assertTrue(os.path.exists(self.wakes))


if __name__ == "__main__":
    unittest.main()
