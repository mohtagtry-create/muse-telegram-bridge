"""Tests for the fast-delivery layer: keep-alive transport, in-poller
relay, the CLI fast path and the in-flight wait of the final-send claim.

Everything runs locally: a throwaway HTTP server stands in for the Bot
API, and `telegram.call` is mocked where the network is not the subject.
"""
import http.client
import http.server
import json
import os
import socket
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
import bridge_net  # noqa: E402
import relay  # noqa: E402
import telegram  # noqa: E402

OWNER = 12345


# ---------------------------------------------------------------
# a local stand-in for api.telegram.org
# ---------------------------------------------------------------
class _Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    log_message = lambda *a, **k: None  # noqa: E731

    def _reply(self, status, body, extra=None):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        length = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(length)
        self.server.hits.append((self.path, self.client_address[1]))
        method = self.path.rsplit("/", 1)[-1]
        mode = self.server.mode
        if mode == "close_after" and len(self.server.hits) == 1:
            self.server.close_connection_after = True
            self.close_connection = True
        if method == "boom":
            return self._reply(400, {"ok": False, "description": "bad"})
        if method == "moved":
            return self._reply(302, {}, {"Location": "http://x/"})
        if method == "slow":
            time.sleep(0.2)
        return self._reply(200, {"ok": True, "result": {"m": method}})

    do_GET = do_POST


class FakeAPI:
    def __init__(self):
        self.server = http.server.ThreadingHTTPServer(
            ("127.0.0.1", 0), _Handler)
        self.server.hits = []
        self.server.mode = None
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()

    @property
    def hits(self):
        return self.server.hits

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def _plain_connection_factory(port):
    def factory(host, timeout):
        return http.client.HTTPConnection("127.0.0.1", port,
                                          timeout=timeout)
    return factory


class NetCase(unittest.TestCase):
    def setUp(self):
        self.api = FakeAPI()
        self.patch = mock.patch.object(
            bridge_net, "_new_connection",
            _plain_connection_factory(self.api.port))
        self.patch.start()
        bridge_net.close_all()
        for k in bridge_net._stats:
            bridge_net._stats[k] = 0

    def tearDown(self):
        self.patch.stop()
        bridge_net.close_all()
        self.api.close()


class TestKeepAliveTransport(NetCase):
    def req(self, method="getMe", data=None):
        return bridge_net.request("api.telegram.org", "/bottok/" + method,
                                  data, {}, 5, method)

    def test_second_request_reuses_the_connection(self):
        self.req()
        self.req()
        self.assertEqual(bridge_net.stats()["new"], 1)
        self.assertEqual(bridge_net.stats()["reused"], 1)
        ports = {p for _, p in self.api.hits}
        self.assertEqual(len(ports), 1, "two TCP connections were used")

    def test_idle_connection_past_the_limit_is_not_reused(self):
        self.req()
        with mock.patch.object(bridge_net, "IDLE_MAX", 0.05):
            time.sleep(0.15)
            self.req()
        self.assertEqual(bridge_net.stats()["new"], 2)
        self.assertEqual(bridge_net.stats()["dropped_stale"], 1)

    def test_server_closed_idle_connection_is_detected_not_used(self):
        self.req()
        # the server side closes the pooled socket
        conn, _ = bridge_net._idle[0]
        conn.sock.shutdown(socket.SHUT_RDWR)
        time.sleep(0.1)
        # a SEND is never retried, so only the aliveness check can
        # save it from the dead connection
        status, _, _, body = self.req("sendRichMessage", data=b"{}")
        self.assertEqual(status, 200)
        self.assertEqual(bridge_net.stats()["dropped_stale"], 1)
        self.assertEqual(len(self.api.hits), 2)

    def test_dead_reused_connection_retries_safe_methods_once(self):
        self.req("getMe")
        conn, _ = bridge_net._idle[0]
        # make the next use fail after the aliveness check passed
        real = conn.request

        def flaky(*a, **k):
            conn.request = real
            raise ConnectionResetError("stale")
        conn.request = flaky
        status, *_ = self.req("getMe")
        self.assertEqual(status, 200)
        self.assertEqual(bridge_net.stats()["retried"], 1)

    def test_send_is_never_retried_after_a_reused_failure(self):
        self.req("getMe")
        conn, _ = bridge_net._idle[0]

        def flaky(*a, **k):
            raise ConnectionResetError("stale")
        conn.request = flaky
        with self.assertRaises(ConnectionResetError):
            self.req("sendRichMessage", data=b"{}")
        self.assertEqual(bridge_net.stats()["retried"], 0)
        self.assertEqual(
            [h for h in self.api.hits if h[0].endswith("sendRichMessage")],
            [], "the send reached the server despite the failure")

    def test_pool_is_bounded(self):
        threads = [threading.Thread(target=self.req, args=("slow",))
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertLessEqual(bridge_net.stats()["idle"],
                             bridge_net.POOL_MAX)

    def test_warm_opens_the_requested_number_of_connections(self):
        opened = bridge_net.warm("api.telegram.org", "/bottok/getMe", 2)
        self.assertEqual(opened, 2)
        self.assertEqual(bridge_net.stats()["idle"], 2)
        # already warm: nothing more to do
        self.assertEqual(
            bridge_net.warm("api.telegram.org", "/bottok/getMe", 2), 0)


class TestCallThroughKeepAlive(NetCase):
    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, {
            "BRIDGE_HTTP_KEEPALIVE": "1",
            "BRIDGE_DIR": tempfile.mkdtemp()})
        self.env.start()
        self.tok = mock.patch.object(telegram, "get_token",
                                     return_value="TESTTOKEN")
        self.tok.start()
        self.url_check = mock.patch.object(telegram, "check_url",
                                           lambda u: u, create=True)
        self.url_check.start()

    def tearDown(self):
        self.url_check.stop()
        self.tok.stop()
        self.env.stop()
        super().tearDown()

    def test_call_returns_parsed_result_and_reuses_connection(self):
        a = telegram.call("getMe")
        b = telegram.call("getMe")
        self.assertEqual(a["result"]["m"], "getMe")
        self.assertEqual(b["result"]["m"], "getMe")
        self.assertEqual(bridge_net.stats()["new"], 1)

    def test_http_error_keeps_the_httperror_shape(self):
        import urllib.error
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            telegram.call("boom")
        self.assertEqual(ctx.exception.code, 400)
        body = json.loads(ctx.exception.read().decode())
        self.assertEqual(body["description"], "bad")
        self.assertNotIn("TESTTOKEN", str(ctx.exception))

    def test_redirect_is_refused(self):
        with self.assertRaises(Exception) as ctx:
            telegram.call("moved")
        self.assertIn("redirect", str(ctx.exception).lower())

    def test_keepalive_is_off_by_default(self):
        with mock.patch.dict(os.environ, {"BRIDGE_HTTP_KEEPALIVE": ""}):
            self.assertFalse(telegram._keepalive_on())
            self.assertEqual(telegram.keepalive_warm(), 0)


class TestProxyHandling(unittest.TestCase):
    def test_https_proxy_env_builds_a_connect_tunnel_with_auth(self):
        env = {"https_proxy": "http://user:p%40ss@proxy.local:3128"}
        with mock.patch.dict(os.environ, env, clear=False):
            for k in ("no_proxy", "NO_PROXY"):
                os.environ.pop(k, None)
            conn = bridge_net._new_connection("api.telegram.org", 5)
        self.assertEqual((conn.host, conn.port), ("proxy.local", 3128))
        self.assertEqual(conn._tunnel_host, "api.telegram.org")
        self.assertEqual(conn._tunnel_port, 443)
        self.assertTrue(conn._tunnel_headers["Proxy-Authorization"]
                        .startswith("Basic "))
        import base64
        raw = base64.b64decode(
            conn._tunnel_headers["Proxy-Authorization"].split()[1])
        self.assertEqual(raw, b"user:p@ss")

    def test_no_proxy_goes_direct(self):
        env = {"https_proxy": "http://proxy.local:3128",
               "no_proxy": "api.telegram.org"}
        with mock.patch.dict(os.environ, env, clear=False):
            conn = bridge_net._new_connection("api.telegram.org", 5)
        self.assertEqual(conn.host, "api.telegram.org")
        self.assertIsNone(conn._tunnel_host)


# ---------------------------------------------------------------
# final-send claim: waiting on an in-flight claim
# ---------------------------------------------------------------
class TestInFlightWait(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rt = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def test_waiter_is_suppressed_when_the_holder_finishes(self):
        bridge_common.claim_final_send(self.rt, "1:2")
        out = {}

        def waiter():
            out["v"] = bridge_common.wait_final_send(self.rt, "1:2",
                                                     poll=0.05)
        t = threading.Thread(target=waiter)
        t.start()
        time.sleep(0.3)
        self.assertTrue(t.is_alive(), "waiter did not wait")
        bridge_common.finish_final_send(self.rt, "1:2")
        t.join(5)
        self.assertEqual(out["v"], "sent")

    def test_waiter_takes_over_when_the_holder_releases(self):
        bridge_common.claim_final_send(self.rt, "1:2")
        out = {}
        t = threading.Thread(target=lambda: out.update(
            v=bridge_common.wait_final_send(self.rt, "1:2", poll=0.05)))
        t.start()
        time.sleep(0.2)
        bridge_common.release_final_send(self.rt, "1:2")
        t.join(5)
        self.assertEqual(out["v"], "ok")

    def test_a_dead_holder_is_out_waited_never_lost(self):
        # holder claimed and died: no finish, no release
        bridge_common.claim_final_send(self.rt, "1:2")
        t0 = time.monotonic()
        verdict = bridge_common.wait_final_send(
            self.rt, "1:2", ttl=0.6, poll=0.05)
        self.assertEqual(verdict, "ok")
        self.assertLess(time.monotonic() - t0, 3)


class TestSendRichWaitsOnInFlight(unittest.TestCase):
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

    def test_dead_first_worker_does_not_lose_the_answer(self):
        # worker A claimed the send and was killed
        bridge_common.claim_final_send(self.tmp.name, "%d:5" % OWNER)
        sent = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            sent.append(method)
            return {"ok": True, "result": {"message_id": 1}}

        with mock.patch.object(telegram, "call", fake_call), \
                mock.patch.object(bridge_common,
                                  "FINAL_SEND_CLAIM_TTL_SECS", 0.5):
            # wait_final_send reads the TTL at call time via ttl=None
            res = telegram.send_rich(OWNER, "<p>x</p>", draft_id=5)
        self.assertEqual(sent, ["sendRichMessage"])
        self.assertNotIn("duplicate_suppressed", res["result"])


# ---------------------------------------------------------------
# relay: server in-process, real CLI as the client
# ---------------------------------------------------------------
class RelayCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.rt = os.path.join(self.tmp.name, "rt")
        os.makedirs(self.rt)
        self.cfg = os.path.join(self.rt, "config.json")
        with open(self.cfg, "w") as f:
            json.dump({"chat_id": OWNER}, f)
        self.env_patch = mock.patch.dict(os.environ, {
            "BRIDGE_DIR": self.rt,
            "TELEGRAM_CONFIG_FILE": self.cfg,
            "TELEGRAM_HANDLED_FILE": os.path.join(self.rt, "handled.txt"),
            "TELEGRAM_ACK_FILE": os.path.join(self.rt, "handled.txt.ack"),
            "TELEGRAM_SETTINGS_FILE": os.path.join(self.rt,
                                                   "settings.json"),
            "BRIDGE_RELAY": "1"})
        self.env_patch.start()
        self.tok = mock.patch.object(telegram, "get_token",
                                     return_value="TESTTOKEN")
        self.tok.start()
        self.server = relay.start(self.rt, telegram)
        self.assertIsNotNone(self.server)

    def tearDown(self):
        relay.stop(self.server, self.rt)
        self.tok.stop()
        self.env_patch.stop()
        self.tmp.cleanup()

    def cli(self, *args, stdin=None, relay_on=True, env_extra=None):
        env = dict(os.environ)
        env["BRIDGE_RELAY"] = "1" if relay_on else "0"
        env.update(env_extra or {})
        return subprocess.run(
            [sys.executable, os.path.join(REPO, "bin", "telegram.py"),
             *args], input=stdin, capture_output=True, text=True,
            env=env, timeout=60)


class TestRelay(RelayCase):
    def test_socket_is_private(self):
        path = relay.socket_path(self.rt)
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_turn_begin_over_relay_matches_local_output(self):
        via = self.cli("turn_begin", "%d:7" % OWNER)
        local = self.cli("turn_begin", "%d:7" % OWNER, relay_on=False)
        self.assertEqual(via.returncode, 0, via.stderr)
        self.assertEqual(json.loads(via.stdout)["result"]["acked"], True)
        self.assertEqual(json.loads(via.stdout), json.loads(local.stdout))

    def test_reply_runs_inside_the_server_process(self):
        sent = []

        def fake_call(method, params=None, timeout=30, finalizes=None):
            sent.append((method, threading.current_thread().name))
            return {"ok": True, "result": {"message_id": 9}}

        with mock.patch.object(telegram, "call", fake_call):
            out = self.cli("reply", "%d:8" % OWNER, "-",
                           stdin="<p>مرحبا</p>")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual([m for m, _ in sent].count("sendRichMessage"), 1)
        result = json.loads(out.stdout)["result"]
        self.assertTrue(result["sent"])
        with open(os.path.join(self.rt, "handled.txt")) as f:
            self.assertIn("%d:8" % OWNER, f.read().split())

    def test_exit_code_and_stderr_are_relayed(self):
        out = self.cli("reply", "999999999:8", "-", stdin="<p>x</p>")
        local = self.cli("reply", "999999999:8", "-", stdin="<p>x</p>",
                         relay_on=False)
        # a refused chat is reported the same way through the relay
        # and locally: same exit code, same JSON, same stderr text
        self.assertEqual(out.returncode, local.returncode)
        self.assertEqual(out.stdout, local.stdout)
        self.assertEqual(out.stderr.strip(), local.stderr.strip())
        self.assertIn("refused", out.stderr + out.stdout)

    def test_other_commands_are_not_relayed(self):
        reply = relay.execute({"argv": ["send_file", "x"], "env": {}},
                              telegram)
        self.assertIn("reject", reply)
        reply = relay.execute({"argv": ["getme"], "env": {}}, telegram)
        self.assertIn("reject", reply)

    def test_custom_files_are_rejected(self):
        reply = relay.execute(
            {"argv": ["mark_handled", "1:2", "--handled-file", "/x"],
             "env": {}}, telegram)
        self.assertIn("reject", reply)

    def test_environment_mismatch_is_rejected(self):
        reply = relay.execute(
            {"argv": ["mark_handled", "1:2"],
             "env": {"TELEGRAM_HANDLED_FILE": "/somewhere/else.txt"}},
            telegram)
        self.assertIn("environment differs", reply["reject"])

    def test_rejected_request_falls_back_to_local(self):
        out = self.cli("turn_begin", "%d:9" % OWNER,
                       env_extra={"TELEGRAM_SETTINGS_FILE":
                                  os.path.join(self.tmp.name, "other.json")})
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(json.loads(out.stdout)["result"]["acked"])

    def test_concurrent_requests_do_not_mix_output(self):
        results = {}

        def run(i):
            out = self.cli("turn_begin", "%d:%d" % (OWNER, 100 + i))
            results[i] = out

        threads = [threading.Thread(target=run, args=(i,))
                   for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        for i, out in results.items():
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertEqual(json.loads(out.stdout)["result"]["key"],
                             "%d:%d" % (OWNER, 100 + i))

    def test_peer_of_another_user_is_not_served(self):
        # the server checks SO_PEERCRED against its own uid
        with mock.patch.object(relay, "_peer_uid",
                               return_value=os.getuid() + 1):
            c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            c.connect(relay.socket_path(self.rt))
            c.settimeout(5)
            try:
                c.sendall(b'{"argv": ["turn_begin", "1:2"], "env": {}}\n')
                data = c.recv(1024)
            except (ConnectionResetError, BrokenPipeError):
                data = b""
            self.assertEqual(data, b"")  # closed, nothing served
            c.close()

    def test_garbage_request_does_not_kill_the_server(self):
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        c.connect(relay.socket_path(self.rt))
        c.sendall(b"not json\n")
        c.settimeout(5)
        self.assertIn(b"reject", c.recv(1024))
        c.close()
        out = self.cli("turn_begin", "%d:11" % OWNER)
        self.assertEqual(out.returncode, 0, out.stderr)


class TestRelayOffByDefault(unittest.TestCase):
    def test_without_the_variable_the_client_never_touches_the_socket(self):
        with tempfile.TemporaryDirectory() as rt:
            # a socket that would hang the client if it were used
            srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            srv.bind(os.path.join(rt, "relay.sock"))
            srv.listen(1)
            with open(os.path.join(rt, "config.json"), "w") as f:
                json.dump({"chat_id": OWNER}, f)
            env = dict(os.environ, BRIDGE_DIR=rt,
                       TELEGRAM_CONFIG_FILE=os.path.join(rt, "config.json"))
            env.pop("BRIDGE_RELAY", None)
            t0 = time.monotonic()
            out = subprocess.run(
                [sys.executable,
                 os.path.join(REPO, "bin", "telegram.py"),
                 "turn_begin", "%d:1" % OWNER],
                capture_output=True, text=True, env=env, timeout=30)
            srv.close()
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertLess(time.monotonic() - t0, 10)

    def test_missing_socket_falls_back_quickly(self):
        with tempfile.TemporaryDirectory() as rt:
            with open(os.path.join(rt, "config.json"), "w") as f:
                json.dump({"chat_id": OWNER}, f)
            env = dict(os.environ, BRIDGE_DIR=rt, BRIDGE_RELAY="1",
                       TELEGRAM_CONFIG_FILE=os.path.join(rt, "config.json"))
            out = subprocess.run(
                [sys.executable,
                 os.path.join(REPO, "bin", "telegram.py"),
                 "turn_begin", "%d:1" % OWNER],
                capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_dead_socket_file_falls_back(self):
        with tempfile.TemporaryDirectory() as rt:
            s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            s.bind(os.path.join(rt, "relay.sock"))
            s.close()  # file exists, nobody listens
            with open(os.path.join(rt, "config.json"), "w") as f:
                json.dump({"chat_id": OWNER}, f)
            env = dict(os.environ, BRIDGE_DIR=rt, BRIDGE_RELAY="1",
                       TELEGRAM_CONFIG_FILE=os.path.join(rt, "config.json"))
            out = subprocess.run(
                [sys.executable,
                 os.path.join(REPO, "bin", "telegram.py"),
                 "turn_begin", "%d:1" % OWNER],
                capture_output=True, text=True, env=env, timeout=30)
        self.assertEqual(out.returncode, 0, out.stderr)


class TestPollerHooks(unittest.TestCase):
    def test_note_activity_warms_only_when_keepalive_is_on(self):
        import poller
        with mock.patch.object(telegram, "keepalive_warm") as warm:
            with mock.patch.dict(os.environ,
                                 {"BRIDGE_HTTP_KEEPALIVE": ""}):
                poller._note_activity()
                time.sleep(0.1)
            warm.assert_not_called()
            with mock.patch.dict(os.environ,
                                 {"BRIDGE_HTTP_KEEPALIVE": "1"}):
                poller._note_activity()
                time.sleep(0.2)
            warm.assert_called_once()


class TestRecoveryTunables(unittest.TestCase):
    def _attempts(self, value):
        env = dict(os.environ)
        if value is None:
            env.pop("BRIDGE_MAX_RETRY_ATTEMPTS", None)
        else:
            env["BRIDGE_MAX_RETRY_ATTEMPTS"] = value
        out = subprocess.run(
            [sys.executable, "-c",
             "import bridge_common as b; print(b.MAX_RETRY_ATTEMPTS)"],
            cwd=os.path.join(REPO, "poller"), env=env,
            capture_output=True, text=True, timeout=30)
        return int(out.stdout.strip())

    def test_max_retry_attempts_env(self):
        self.assertEqual(self._attempts(None), 4)
        self.assertEqual(self._attempts("8"), 8)
        self.assertEqual(self._attempts("999"), 20)   # capped
        self.assertEqual(self._attempts("0"), 4)      # below floor
        self.assertEqual(self._attempts("abc"), 4)

    def test_keeper_interval_follows_the_ttl(self):
        def interval_for(ttl):
            captured = {}

            def fake_popen(cmd, **kw):
                captured["cmd"] = cmd
                return mock.Mock()
            with mock.patch.dict(os.environ, {"BRIDGE_ACK_KEEPER": "1"}), \
                    mock.patch.object(bridge_common, "ACK_TTL_SECS", ttl), \
                    mock.patch.object(telegram.subprocess, "Popen",
                                      fake_popen):
                telegram.start_ack_keeper("1:2")
            cmd = captured["cmd"]
            return float(cmd[cmd.index("--interval") + 1])
        self.assertEqual(interval_for(30), 10.0)    # 3 acks per TTL
        self.assertEqual(interval_for(75), 20.0)    # capped
        self.assertEqual(interval_for(1800), 20.0)
        self.assertEqual(interval_for(3), 2.0)      # floored


if __name__ == "__main__":
    unittest.main()
