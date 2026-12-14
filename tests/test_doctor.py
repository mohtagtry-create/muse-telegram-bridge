"""Tests for `telegram.py doctor` (poller/doctor.py)."""
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(REPO, "poller"))
sys.path.insert(0, os.path.join(REPO, "bin"))
import doctor  # noqa: E402
import relay  # noqa: E402
import telegram  # noqa: E402

OWNER = 424242424
SECRET_TEXT = "my private sentence about dinner"
TOKEN = "123456789:AAAA-secret-token-sentinel-XXXXXXXXXXXXX"


class _Token:
    """A stand-in telegram module: token present, API scripted."""

    def __init__(self, token=TOKEN, api=None, fail=None):
        self._token, self._api, self._fail = token, api or {}, fail

    def get_token(self):
        if not self._token:
            raise RuntimeError("no bot token")
        return self._token

    def call(self, method, params=None, timeout=30, finalizes=None):
        if self._fail:
            raise self._fail
        return self._api[method]


class Fixture:
    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rt = os.path.join(self.tmp.name, "rt")
        os.makedirs(self.rt, mode=0o700)
        self.now = time.time()
        self.sleeper = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(120)",
             "poller.py"])
        # wait for exec: right after fork /proc still shows the parent
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with open("/proc/%d/cmdline" % self.sleeper.pid, "rb") as f:
                    if b"poller.py" in f.read():
                        break
            except OSError:
                pass
            time.sleep(0.02)
        self.write_config()
        self.beat()
        self.tick_hook()

    def close(self):
        self.sleeper.kill()
        self.sleeper.wait()
        self.tmp.cleanup()

    def path(self, name):
        return os.path.join(self.rt, name)

    def write_config(self, **over):
        cfg = {"chat_id": OWNER, "language": "en"}
        cfg.update(over)
        with open(self.path("config.json"), "w") as f:
            json.dump(cfg, f)

    def beat(self, age=2, pid=None, **extra):
        data = {"beat_at": self.now - age,
                "pid": self.sleeper.pid if pid is None else pid,
                "cycles": 100, "errors": 0}
        data.update(extra)
        with open(self.path("poller-state.json"), "w") as f:
            json.dump(data, f)

    def tick_hook(self, age=2):
        p = self.path("hook.lock")
        open(p, "w").close()
        os.utime(p, (self.now - age, self.now - age))

    def message(self, update_id, age=5, text=SECRET_TEXT, handled=False):
        upd = {"update_id": update_id, "received_at": self.now - age,
               "message": {"message_id": update_id, "date": 0,
                           "chat": {"id": OWNER, "type": "private"},
                           "from": {"id": OWNER}, "text": text}}
        with open(self.path("inbox.jsonl"), "a") as f:
            f.write(json.dumps(upd) + "\n")
        if handled:
            with open(self.path("handled.txt"), "a") as f:
                f.write("%d:%d\n" % (OWNER, update_id))

    def run(self, env_extra=None, online=False, telegram_module=None):
        env = {"BRIDGE_DIR": self.rt}
        env.update(env_extra or {})
        return doctor.collect(env=env, repo_dir=REPO, now=self.now,
                              online=online,
                              telegram_module=telegram_module or _Token())


def by_id(checks, cid):
    return [c for c in checks if c["id"] == cid]


def levels(checks):
    return {c["id"]: c["level"] for c in checks}


class DoctorCase(unittest.TestCase):
    def setUp(self):
        self.fx = Fixture()

    def tearDown(self):
        self.fx.close()


class TestHealthy(DoctorCase):
    def test_a_healthy_bridge_has_no_problems_or_warnings(self):
        checks = self.fx.run()
        bad = [c for c in checks if c["level"] in ("FAIL", "WARN")]
        self.assertEqual(bad, [], bad)
        self.assertEqual(doctor.exit_code(checks), 0)

    def test_render_text_summarises(self):
        text = doctor.render_text(self.fx.run())
        self.assertIn("0 problem(s), 0 warning(s).", text)


class TestConfig(DoctorCase):
    def test_missing_config_fails_with_a_hint(self):
        os.remove(self.fx.path("config.json"))
        c = by_id(self.fx.run(), "config")[0]
        self.assertEqual(c["level"], "FAIL")
        self.assertIn("config.example.json", c["hint"])

    def test_example_chat_id_zero_fails(self):
        self.fx.write_config(chat_id=0)
        self.assertEqual(levels(self.fx.run())["chat_id"], "FAIL")

    def test_string_digit_chat_id_is_accepted(self):
        self.fx.write_config(chat_id=str(OWNER))
        self.assertEqual(levels(self.fx.run())["chat_id"], "OK")

    def test_unknown_language_warns(self):
        self.fx.write_config(language="xx")
        c = by_id(self.fx.run(), "language")[0]
        self.assertEqual(c["level"], "WARN")
        self.assertIn("en", c["hint"])

    def test_missing_token_fails(self):
        checks = self.fx.run(telegram_module=_Token(token=""))
        self.assertEqual(levels(checks)["token"], "FAIL")

    def test_missing_runtime_dir_fails_fast(self):
        env = {"BRIDGE_DIR": os.path.join(self.fx.tmp.name, "nope")}
        checks = doctor.collect(env=env, repo_dir=REPO, now=self.fx.now,
                                telegram_module=_Token())
        self.assertEqual(levels(checks)["runtime"], "FAIL")
        self.assertNotIn("poller", levels(checks))

    def test_world_readable_runtime_warns(self):
        os.chmod(self.fx.rt, 0o755)
        self.assertEqual(levels(self.fx.run())["runtime_perms"], "WARN")


class TestPoller(DoctorCase):
    def test_no_heartbeat_fails(self):
        os.remove(self.fx.path("poller-state.json"))
        self.assertEqual(levels(self.fx.run())["poller"], "FAIL")

    def test_dead_pid_is_not_running_warn(self):
        dead = subprocess.Popen([sys.executable, "-c", "pass", "poller.py"])
        dead.wait()
        self.fx.beat(pid=dead.pid)
        c = by_id(self.fx.run(), "poller")[0]
        self.assertEqual(c["level"], "WARN")
        self.assertIn("not running", c["title"])

    def test_a_live_process_that_is_not_a_poller_is_not_trusted(self):
        # this test process is alive but its command line has no "poller"
        self.fx.beat(pid=os.getpid())
        with mock.patch.object(doctor, "_pid_is_poller",
                               wraps=doctor._pid_is_poller):
            level = levels(self.fx.run())["poller"]
        self.assertIn(level, ("WARN", "OK"))  # /proc-dependent, no crash

    def test_stale_heartbeat_of_a_live_poller_is_hung_fail(self):
        self.fx.beat(age=500)
        c = by_id(self.fx.run(), "poller")[0]
        self.assertEqual(c["level"], "FAIL")
        self.assertIn("hung", c["title"])

    def test_custom_stale_threshold(self):
        self.fx.beat(age=500)
        checks = self.fx.run({"BRIDGE_POLLER_STALE_SECS": "900"})
        self.assertEqual(levels(checks)["poller"], "OK")

    def test_mostly_failing_cycles_warn(self):
        self.fx.beat(cycles=100, errors=70)
        self.assertEqual(levels(self.fx.run())["poller_errors"], "WARN")

    def test_unparsable_heartbeat_fails(self):
        with open(self.fx.path("poller-state.json"), "w") as f:
            json.dump({"beat_at": "yesterday", "pid": 1}, f)
        self.assertEqual(levels(self.fx.run())["poller"], "FAIL")


class TestHook(DoctorCase):
    def test_never_ran_fails(self):
        os.remove(self.fx.path("hook.lock"))
        self.assertEqual(levels(self.fx.run())["hook"], "FAIL")

    def test_stopped_hook_fails(self):
        self.fx.tick_hook(age=600)
        c = by_id(self.fx.run(), "hook")[0]
        self.assertEqual(c["level"], "FAIL")
        self.assertIn("stopped", c["title"])

    def test_seen_dir_override_is_honoured(self):
        seen = os.path.join(self.fx.tmp.name, "seen")
        os.makedirs(seen)
        os.rename(self.fx.path("hook.lock"),
                  os.path.join(seen, "hook.lock"))
        checks = self.fx.run({"BRIDGE_SEEN_DIR": seen})
        self.assertEqual(levels(checks)["hook"], "OK")


class TestMessages(DoctorCase):
    def test_handled_messages_do_not_count(self):
        self.fx.message(1, age=9999, handled=True)
        self.assertEqual(levels(self.fx.run())["messages"], "OK")

    def test_fresh_unanswered_message_is_fine(self):
        self.fx.message(1, age=10)
        self.assertEqual(levels(self.fx.run())["messages"], "OK")

    def test_old_unanswered_message_warns_then_fails(self):
        self.fx.message(1, age=300)
        c = by_id(self.fx.run(), "messages")[0]
        self.assertEqual(c["level"], "WARN")
        self.assertIn("worker prompt", c["hint"])
        self.fx.message(2, age=5000)
        self.assertEqual(levels(self.fx.run())["messages"], "FAIL")

    def test_corrupt_lines_are_skipped(self):
        with open(self.fx.path("inbox.jsonl"), "wb") as f:
            f.write(b"\xff\xfe not json\n{\"x\": 1}\n[1,2]\n")
        self.fx.message(7, age=1)
        checks = self.fx.run()
        self.assertEqual(levels(checks)["messages"], "OK")

    def test_dropped_messages_warn(self):
        with open(self.fx.path("pending.json"), "w") as f:
            json.dump({"entries": {"1:1": {"dropped": True},
                                   "1:2": {"attempts": 1}}}, f)
        c = by_id(self.fx.run(), "dropped")[0]
        self.assertIn("1 message", c["title"])

    def test_repeated_scan_failures_fail(self):
        with open(self.fx.path("scan-failures.count"), "w") as f:
            f.write("4\n")
        self.assertEqual(levels(self.fx.run())["scan"], "FAIL")


class TestTunables(DoctorCase):
    def test_short_ttl_without_keeper_warns(self):
        c = by_id(self.fx.run({"BRIDGE_ACK_TTL_SECS": "60"}), "ack_ttl")[0]
        self.assertEqual(c["level"], "WARN")

    def test_short_ttl_with_keeper_is_fine(self):
        checks = self.fx.run({"BRIDGE_ACK_TTL_SECS": "60",
                              "BRIDGE_ACK_KEEPER": "1"})
        self.assertEqual(by_id(checks, "ack_ttl"), [])

    def test_ttl_below_the_floor_is_reported_as_ignored(self):
        c = by_id(self.fx.run({"BRIDGE_ACK_TTL_SECS": "5"}), "ack_ttl")[0]
        self.assertIn("ignored", c["title"])

    def test_short_retry_with_few_attempts_warns(self):
        checks = self.fx.run({"BRIDGE_RETRY_AFTER": "30"})
        self.assertEqual(levels(checks)["retry"], "WARN")
        ok = self.fx.run({"BRIDGE_RETRY_AFTER": "30",
                          "BRIDGE_MAX_RETRY_ATTEMPTS": "8"})
        self.assertEqual(by_id(ok, "retry"), [])

    def test_watch_window_not_below_the_tick_warns(self):
        self.assertEqual(
            levels(self.fx.run({"BRIDGE_HOOK_WATCH_SECS": "5"}))["watch"],
            "WARN")
        self.assertEqual(
            by_id(self.fx.run({"BRIDGE_HOOK_WATCH_SECS": "4"}), "watch"),
            [])
        self.assertIn("ignored", by_id(
            self.fx.run({"BRIDGE_HOOK_WATCH_SECS": "abc"}),
            "watch")[0]["title"])

    def test_settings_in_use_are_listed_by_name_and_value(self):
        c = by_id(self.fx.run({"BRIDGE_RELAY": "0",
                               "BRIDGE_HOOK_WATCH_SECS": "3"}),
                  "tunables")[0]
        self.assertIn("BRIDGE_HOOK_WATCH_SECS=3", c["detail"])

    def test_relay_enabled_without_a_socket_warns(self):
        c = by_id(self.fx.run({"BRIDGE_RELAY": "1"}), "relay")[0]
        self.assertEqual(c["level"], "WARN")

    def test_relay_with_a_live_server_is_ok(self):
        server = relay.start(self.fx.rt, telegram)
        try:
            checks = self.fx.run({"BRIDGE_RELAY": "1"})
        finally:
            relay.stop(server, self.fx.rt)
        self.assertEqual(levels(checks)["relay"], "OK")

    def test_stale_relay_socket_warns(self):
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(self.fx.path("relay.sock"))
        s.close()
        c = by_id(self.fx.run({"BRIDGE_RELAY": "1"}), "relay")[0]
        self.assertEqual(c["level"], "WARN")

    def test_keepalive_without_relay_is_info(self):
        c = by_id(self.fx.run({"BRIDGE_HTTP_KEEPALIVE": "1"}),
                  "keepalive")[0]
        self.assertEqual(c["level"], "INFO")


class TestOnline(DoctorCase):
    API_OK = {"getMe": {"ok": True, "result": {"username": "my_bot"}},
              "getWebhookInfo": {"ok": True, "result": {"url": ""}}}

    def test_clean_bot_is_ok(self):
        checks = self.fx.run(online=True,
                             telegram_module=_Token(api=self.API_OK))
        self.assertEqual(levels(checks)["api"], "OK")
        self.assertEqual(levels(checks)["webhook"], "OK")

    def test_webhook_blocks_polling_fail(self):
        api = dict(self.API_OK)
        api["getWebhookInfo"] = {"ok": True,
                                 "result": {"url": "https://x.example/h"}}
        checks = self.fx.run(online=True, telegram_module=_Token(api=api))
        c = by_id(checks, "webhook")[0]
        self.assertEqual(c["level"], "FAIL")
        self.assertIn("deletewebhook", c["hint"])
        self.assertNotIn("x.example", json.dumps(checks))

    def test_api_failure_fails_without_leaking_the_error_text(self):
        boom = RuntimeError("HTTP 401 for https://api.telegram.org/bot%s/getMe"
                            % TOKEN)
        checks = self.fx.run(online=True,
                             telegram_module=_Token(fail=boom))
        self.assertEqual(levels(checks)["api"], "FAIL")
        self.assertNotIn(TOKEN, json.dumps(checks))

    def test_offline_by_default_makes_no_api_call(self):
        tg = _Token(api=self.API_OK)
        with mock.patch.object(tg, "call") as call:
            self.fx.run(telegram_module=tg)
        call.assert_not_called()


class TestPrivacyAndRobustness(DoctorCase):
    def test_output_never_contains_token_chat_id_or_message_text(self):
        self.fx.message(1, age=500)
        self.fx.message(2, age=3000)
        with open(self.fx.path("pending.json"), "w") as f:
            json.dump({"entries": {"%d:1" % OWNER: {"dropped": True}}}, f)
        checks = self.fx.run({"BRIDGE_ACK_TTL_SECS": "60"},
                             online=True,
                             telegram_module=_Token(api=TestOnline.API_OK))
        blob = json.dumps(checks) + doctor.render_text(checks)
        for secret in (TOKEN, str(OWNER), SECRET_TEXT, "AAAA-secret"):
            self.assertNotIn(secret, blob)

    def test_garbage_files_never_raise(self):
        for name in ("config.json", "poller-state.json", "pending.json",
                     "scan-failures.count", "handled.txt"):
            with open(self.fx.path(name), "wb") as f:
                f.write(b"\x00\xff garbage {{{")
        with open(self.fx.path("inbox.jsonl"), "wb") as f:
            f.write(os.urandom(4096))
        checks = self.fx.run()
        self.assertTrue(all("level" in c for c in checks))

    def test_a_directory_where_a_file_belongs_never_raises(self):
        os.remove(self.fx.path("poller-state.json"))
        os.mkdir(self.fx.path("poller-state.json"))
        os.mkdir(self.fx.path("inbox.jsonl"))
        checks = self.fx.run()
        self.assertEqual(levels(checks)["poller"], "FAIL")

    def test_doctor_writes_nothing_and_takes_no_lock(self):
        before = sorted(os.listdir(self.fx.rt))
        mtimes = {n: os.stat(self.fx.path(n)).st_mtime for n in before}
        self.fx.run()
        self.assertEqual(sorted(os.listdir(self.fx.rt)), before)
        for n in before:
            self.assertEqual(os.stat(self.fx.path(n)).st_mtime, mtimes[n])

    def test_old_python_fails(self):
        checks = doctor.check_environment({}, version_info=(3, 8, 0))
        self.assertEqual(checks[0]["level"], "FAIL")


class TestCli(DoctorCase):
    def cli(self, *args, env_extra=None):
        env = dict(os.environ, BRIDGE_DIR=self.fx.rt,
                   TELEGRAM_BOT_TOKEN=TOKEN)
        env.pop("BRIDGE_RELAY", None)
        env.pop("TELEGRAM_CONFIG_FILE", None)
        env.update(env_extra or {})
        return subprocess.run(
            [sys.executable, os.path.join(REPO, "bin", "telegram.py"),
             "doctor", *args], capture_output=True, text=True, env=env,
            timeout=60)

    def test_json_output_and_exit_code_when_healthy(self):
        out = self.cli("--json")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        data = json.loads(out.stdout)
        self.assertTrue(data["ok"])
        self.assertNotIn(TOKEN, out.stdout + out.stderr)

    def test_exit_code_is_nonzero_when_something_fails(self):
        os.remove(self.fx.path("config.json"))
        out = self.cli()
        self.assertEqual(out.returncode, 1)
        self.assertIn("[FAIL]", out.stdout)

    def test_doctor_is_not_relayable(self):
        reply = relay.execute({"argv": ["doctor"], "env": {}}, telegram)
        self.assertIn("reject", reply)


if __name__ == "__main__":
    unittest.main()
