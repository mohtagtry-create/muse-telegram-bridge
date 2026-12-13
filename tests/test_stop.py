"""Tests for the owner stop controls (/stop, /stopall).

The poller acts at claim time: it records the cancelled keys
in runtime/stop.json and marks them (and the stop command
itself) handled. The scan never (re-)wakes a stopped key, and
the delivery path in bin/telegram.py suppresses a stopped
turn's answer, delivering only the "⏹ متوقف شد" notice.
Locked mode must never block the owner's brake."""
import json
import os
import sys
import tempfile
import time
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "poller"))
sys.path.insert(0, os.path.join(HERE, "..", "bin"))
import bridge_common as bc  # noqa: E402
import poller  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402

OWNER = 111111111


def _msg(update_id, message_id, text):
    return {"update_id": update_id, "message": {
        "message_id": message_id, "date": int(time.time()),
        "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
        "chat": {"id": OWNER, "type": "private"}, "text": text}}


class TestStopGate(unittest.TestCase):
    def test_stop_and_stopall_are_control(self):
        for text in ("/stop", "/stopall"):
            command, _args, cls, gate = bc.parse_typed_command(text)
            self.assertEqual((cls, gate), ("command", "control"))

    def test_locked_mode_never_blocks_stop(self):
        for text in ("/stop", "/stopall"):
            command, _args, cls, gate = bc.parse_typed_command(
                text, locked=True)
            self.assertEqual((cls, gate), ("command", "control"),
                             f"{text} must survive locked mode")

    def test_classify_stop_payload(self):
        _kind, payload = bc.classify(_msg(1, 10, "/stop"), OWNER)
        self.assertEqual(payload["parsed_command"], "stop")
        self.assertEqual(payload["gate_class"], "control")


class TestStopMarker(unittest.TestCase):
    def test_roundtrip_and_merge(self):
        with tempfile.TemporaryDirectory() as d:
            bc.write_stop_marker(d, "current", OWNER, 50,
                                 [f"{OWNER}:40"])
            self.assertTrue(bc.is_key_stopped(d, f"{OWNER}:40"))
            self.assertFalse(bc.is_key_stopped(d, f"{OWNER}:41"))
            # A later stop merges: earlier keys stay cancelled.
            marker = bc.write_stop_marker(d, "all", OWNER, 60,
                                          [f"{OWNER}:55"])
            self.assertEqual(marker["scope"], "all")
            self.assertTrue(bc.is_key_stopped(d, f"{OWNER}:40"))
            self.assertTrue(bc.is_key_stopped(d, f"{OWNER}:55"))

    def test_corrupt_marker_is_no_stop(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "stop.json"), "w") as f:
                f.write("{corrupt")
            self.assertFalse(bc.is_key_stopped(d, f"{OWNER}:1"))


class StopRuntimeCase(unittest.TestCase):
    """Runtime layout: msg 10 in progress (placeholder), msg 11
    queued (inbox only), handled.txt empty."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.runtime = d
        self.inbox = os.path.join(d, "inbox.jsonl")
        self.handled = os.path.join(d, "handled.txt")
        with open(self.inbox, "w") as f:
            for upd in (_msg(1, 10, "long task"),
                        _msg(2, 11, "queued task")):
                f.write(json.dumps(upd, ensure_ascii=False) + "\n")
        open(self.handled, "w").close()
        with open(os.path.join(d, "placeholders.json"), "w") as f:
            json.dump({f"{OWNER}:10": {"draft_id": 10}}, f)

    def tearDown(self):
        self.tmp.cleanup()

    def _handled_keys(self):
        with open(self.handled) as f:
            return {line.strip() for line in f if line.strip()}

    def _payload(self, update_id, message_id, text):
        _kind, payload = bc.classify(
            _msg(update_id, message_id, text), OWNER)
        return payload


class TestHandleStop(StopRuntimeCase):
    def test_stop_cancels_only_current(self):
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER,
            self._payload(3, 12, "/stop"))
        self.assertEqual(stopped, [f"{OWNER}:10"])
        handled = self._handled_keys()
        self.assertIn(f"{OWNER}:10", handled)
        self.assertIn(f"{OWNER}:12", handled)  # the stop itself
        self.assertNotIn(f"{OWNER}:11", handled)  # queue survives
        self.assertTrue(bc.is_key_stopped(self.runtime,
                                          f"{OWNER}:10"))
        self.assertFalse(bc.is_key_stopped(self.runtime,
                                           f"{OWNER}:11"))

    def test_stopall_cancels_current_and_queue(self):
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER,
            self._payload(3, 12, "/stopall"))
        self.assertEqual(stopped, [f"{OWNER}:10", f"{OWNER}:11"])
        handled = self._handled_keys()
        self.assertIn(f"{OWNER}:11", handled)
        self.assertIn(f"{OWNER}:12", handled)
        marker = bc.load_stop_marker(self.runtime)
        self.assertEqual(marker["scope"], "all")

    def test_stop_with_nothing_in_progress(self):
        os.unlink(os.path.join(self.runtime, "placeholders.json"))
        with open(self.inbox, "w") as f:
            f.write(json.dumps(_msg(1, 10, "long task")) + "\n")
        with open(self.handled, "a") as f:
            f.write(f"{OWNER}:10\n")
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER,
            self._payload(3, 12, "/stop"))
        self.assertEqual(stopped, [])
        self.assertIn(f"{OWNER}:12", self._handled_keys())

    def test_stop_placeholder_race_cancels_the_turn(self):
        # Regression (Claude review): the thinking placeholder
        # is created asynchronously, so a /stop claimed before
        # it exists used to cancel NOTHING while still announcing
        # "stopped". With no placeholder yet, /stop must fall
        # back to the newest unhandled inbox turn older than the
        # stop command — here the one task the owner means.
        os.unlink(os.path.join(self.runtime, "placeholders.json"))
        with open(self.inbox, "w") as f:
            f.write(json.dumps(_msg(1, 10, "long task")) + "\n")
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER,
            self._payload(3, 12, "/stop"))
        self.assertEqual(stopped, [f"{OWNER}:10"])
        self.assertTrue(bc.is_key_stopped(self.runtime,
                                          f"{OWNER}:10"))
        self.assertIn(f"{OWNER}:10", self._handled_keys())

    def test_stop_fallback_prefers_newest_unhandled(self):
        # No placeholders at all: the newest unhandled turn
        # older than the stop is the current work.
        os.unlink(os.path.join(self.runtime, "placeholders.json"))
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER,
            self._payload(3, 12, "/stop"))
        self.assertEqual(stopped, [f"{OWNER}:11"])

    def test_stop_notice_text_differs_when_nothing_cancelled(self):
        # When a stop cancels nothing, the owner must be told
        # so — not given the plain "stopped" notice.
        nothing = poller._stop_notice_text(
            [], runtime_dir=self.runtime)
        stopped = poller._stop_notice_text(
            [f"{OWNER}:10"], runtime_dir=self.runtime)
        self.assertNotEqual(nothing, stopped)
        self.assertEqual(
            nothing,
            bc.get_string("stop_nothing_notice",
                          runtime_dir=self.runtime))
        self.assertEqual(
            stopped,
            bc.get_string("stopped_notice",
                          runtime_dir=self.runtime))

    def test_signal_target_skips_stop(self):
        payload = self._payload(3, 12, "/stop")
        self.assertIsNone(poller.signal_target(payload, OWNER))


class TestScanHonoursStop(StopRuntimeCase):
    def test_stopped_message_never_woken(self):
        bc.write_stop_marker(self.runtime, "all", OWNER, 12,
                             [f"{OWNER}:10", f"{OWNER}:11"])
        payload, _w = scan_inbox.scan(
            self.inbox, os.path.join(self.runtime, "seen.json"),
            os.path.join(self.runtime, "pending.json"),
            self.handled, OWNER, retry_after=600)
        self.assertEqual(payload["new_messages"], [])

    def _scan(self):
        return scan_inbox.scan(
            self.inbox, os.path.join(self.runtime, "seen.json"),
            os.path.join(self.runtime, "pending.json"),
            self.handled, OWNER, retry_after=600)

    def test_control_command_never_woken_by_scan(self):
        # Regression (Claude review): the scan itself must skip
        # control commands, not rely on the poller having marked
        # them handled first. In the window between the inbox
        # append and the poller's claim-time handling, a
        # hook-driven scan used to wake /stop as a normal turn.
        # No stop marker and an empty handled.txt here: the scan
        # alone has to keep the control command out.
        with open(self.inbox, "w") as f:
            f.write(json.dumps(_msg(3, 12, "/stop")) + "\n")
            f.write(json.dumps(_msg(4, 13, "hello")) + "\n")
        payload, _w = self._scan()
        self.assertEqual(
            [m["message_id"] for m in payload["new_messages"]],
            [13])
        self.assertEqual(payload["pending"], 1)

    def test_control_pending_entry_is_dropped(self):
        # A control payload that somehow landed in pending.json
        # (written by an older scan) is dropped, never re-woken.
        _kind, control = bc.classify(_msg(3, 12, "/stop"), OWNER)
        pending = {"entries": {"3": {
            "payload": control, "woken_at": time.time(),
            "first_woken_at": time.time(), "attempts": 1}}}
        with open(os.path.join(self.runtime, "pending.json"),
                  "w") as f:
            json.dump(pending, f)
        with open(self.inbox, "w") as f:
            f.write(json.dumps(_msg(3, 12, "/stop")) + "\n")
        payload, _w = self._scan()
        self.assertEqual(payload["new_messages"], [])
        self.assertEqual(payload["pending"], 0)


class TestDeliveryHonoursStop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = self.tmp.name
        bc.write_stop_marker(self.runtime, "all", OWNER, 12,
                             [f"{OWNER}:10"])
        self._env = mock.patch.dict(
            os.environ, {"BRIDGE_DIR": self.runtime})
        self._env.start()

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def test_reply_suppressed_notice_only(self):
        sent = []
        with mock.patch.object(
                telegram, "send_rich",
                side_effect=AssertionError("answer must not send")), \
                mock.patch.object(
                    telegram, "send_text",
                    side_effect=lambda c, t, **kw: sent.append(t)):
            out = telegram.reply(f"{OWNER}:10", "<p>the answer</p>")
        self.assertTrue(out["stopped"])
        self.assertTrue(out["notice_sent"])
        self.assertTrue(out["handled"])
        self.assertFalse(out["sent"])
        self.assertEqual(sent, [telegram.STOP_NOTICE])
        with open(os.path.join(self.runtime, "handled.txt")) as f:
            self.assertIn(f"{OWNER}:10",
                          {line.strip() for line in f if line.strip()})

    def test_stop_notice_sent_as_html(self):
        # The delivery-path stop notice goes through send_text
        # with parse_mode=HTML, like every other bot message.
        calls = []
        with mock.patch.object(
                telegram, "send_text",
                side_effect=lambda c, t, **kw: calls.append(kw)):
            sent = telegram._send_stop_notice(OWNER, reply_to=77)
        self.assertTrue(sent)
        self.assertEqual(calls[0].get("parse_mode"), "HTML")

    def test_reply_unaffected_for_other_key(self):
        with mock.patch.object(
                telegram, "send_rich",
                return_value={"ok": True}) as rich, \
                mock.patch.object(telegram, "send_text"):
            out = telegram.reply(f"{OWNER}:99", "<p>fine</p>")
        self.assertTrue(out["sent"])
        self.assertNotIn("stopped", out)
        rich.assert_called_once()

    def test_send_rich_finalize_suppressed(self):
        with mock.patch.object(
                telegram, "call",
                side_effect=AssertionError("API must not be hit")), \
                mock.patch.object(telegram, "send_text") as notice:
            out = telegram.send_rich(OWNER, "<p>answer</p>",
                                     draft_id=10)
        self.assertEqual(out["result"], {"stopped": True})
        notice.assert_called_once()

    def test_send_rich_draft_suppressed(self):
        with mock.patch.object(
                telegram, "call",
                side_effect=AssertionError("API must not be hit")):
            out = telegram.send_rich_draft(OWNER, 10, "<p>part</p>")
        self.assertEqual(out["result"], {"stopped": True})

    def test_bot_commands_include_stop(self):
        names = [c["command"] for c in telegram.BOT_COMMANDS]
        self.assertIn("stop", names)
        self.assertIn("stopall", names)

    # Regression (Claude review): the stop guard covered only
    # reply/send_rich/draft/edit_rich. Every other delivery path
    # that carries a turn key (reply_to) must honour it too.

    def test_send_text_suppressed_for_stopped_reply_to(self):
        chunks = []

        def fake_chunks(chat_id, texts, **kw):
            chunks.append(list(texts))
            return [{"ok": True, "result": {}}]

        with mock.patch.object(telegram, "_send_chunks",
                               side_effect=fake_chunks):
            out = telegram.send_text(OWNER, "the answer",
                                     reply_to=10)
        # The answer never went out; the only chunk sent is the
        # stop notice itself.
        self.assertEqual(chunks, [[telegram.stop_notice()]])
        self.assertEqual(out, [{"ok": True,
                                "result": {"stopped": True}}])

    def test_send_text_unaffected_for_other_reply_to(self):
        with mock.patch.object(
                telegram, "_send_chunks",
                return_value=[{"ok": True, "result": {}}]) as send:
            out = telegram.send_text(OWNER, "hi", reply_to=99)
        self.assertEqual(out, [{"ok": True, "result": {}}])
        self.assertEqual(send.call_args[0][1], ["hi"])

    def test_send_photo_suppressed_for_stopped_reply_to(self):
        with mock.patch.object(
                telegram, "call_multipart",
                side_effect=AssertionError("API must not be hit")), \
                mock.patch.object(telegram, "send_text") as notice:
            out = telegram.send_photo(OWNER, "/no/such.jpg",
                                      reply_to=10)
        self.assertEqual(out, {"ok": True,
                               "result": {"stopped": True}})
        notice.assert_called_once()

    def test_send_document_suppressed_for_stopped_reply_to(self):
        with mock.patch.object(
                telegram, "call_multipart",
                side_effect=AssertionError("API must not be hit")), \
                mock.patch.object(telegram, "send_text") as notice:
            out = telegram.send_document(OWNER, "/no/such.pdf",
                                         reply_to=10)
        self.assertEqual(out, {"ok": True,
                               "result": {"stopped": True}})
        notice.assert_called_once()

    def test_send_voice_suppressed_for_stopped_reply_to(self):
        with mock.patch.object(
                telegram, "call_multipart",
                side_effect=AssertionError("API must not be hit")), \
                mock.patch.object(telegram, "send_text") as notice:
            out = telegram.send_voice(OWNER, "/no/such.ogg",
                                      reply_to=10)
        self.assertEqual(out, {"ok": True,
                               "result": {"stopped": True}})
        notice.assert_called_once()

    def test_voice_reply_suppressed_before_synthesis(self):
        with mock.patch.object(
                telegram.subprocess, "run",
                side_effect=AssertionError(
                    "synthesis must not run for a stopped turn")), \
                mock.patch.object(telegram, "send_text") as notice:
            out = telegram.voice_reply(OWNER, "fa", "سلام",
                                       reply_to=10)
        self.assertEqual(out, {"ok": True,
                               "result": {"stopped": True}})
        notice.assert_called_once()


if __name__ == "__main__":
    unittest.main()
