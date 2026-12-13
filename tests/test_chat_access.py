"""Tests for the chat-access batch (telegram-chats-access
design): the bridge-side routing state (chat-routing.json),
the open-forwards ledger (chat-forwards.json), the pending
rename state and name validation in bridge_common; the scan
and Groq-lane suppression while a route is active; and the
helper CLI subcommands that expose the state to the worker.

Privacy: only fake ids are used (111111111 and invented
opaque target ids); no real chat id appears anywhere here.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "poller"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))
import bridge_common  # noqa: E402
import fast_lane  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402

OWNER = 111111111
TARGET = "fake-chat-1"
TARGET2 = "fake-chat-2"


class ChatAccessCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name

    def tearDown(self):
        self.tmp.cleanup()

    def _raw(self, name):
        with open(os.path.join(self.dir, name),
                  encoding="utf-8") as f:
            return json.load(f)


class TestRouteState(ChatAccessCase):
    def test_set_get_roundtrip(self):
        route = bridge_common.route_set(
            self.dir, TARGET, "Study chat", now=1000.0)
        self.assertEqual(route["target_chat_id"], TARGET)
        self.assertEqual(route["target_name"], "Study chat")
        self.assertIsNone(route["provider"])
        self.assertEqual(route["selected_at"], 1000.0)
        got = bridge_common.route_get(self.dir)
        self.assertEqual(got, route)

    def test_get_defaults_to_none(self):
        self.assertIsNone(bridge_common.route_get(self.dir))
        self.assertIsNone(bridge_common.route_get(None))
        self.assertIsNone(bridge_common.route_get(
            os.path.join(self.dir, "missing")))

    def test_corrupt_file_reads_as_no_route(self):
        path = os.path.join(self.dir, "chat-routing.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("{not json")
        self.assertIsNone(bridge_common.route_get(self.dir))
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"route": {"target_name": "no id"}}, f)
        self.assertIsNone(bridge_common.route_get(self.dir))

    def test_clear(self):
        bridge_common.route_set(self.dir, TARGET, "Study chat")
        self.assertTrue(bridge_common.route_clear(self.dir))
        self.assertIsNone(bridge_common.route_get(self.dir))
        self.assertFalse(bridge_common.route_clear(self.dir))

    def test_set_rejects_bad_target_ids(self):
        for bad in ("", "   ", None, 123, True, "x" * 201,
                    "bad\x00id", "bad​id"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                bridge_common.route_set(self.dir, bad, "Name")
        self.assertIsNone(bridge_common.route_get(self.dir))

    def test_name_is_sanitized_and_capped(self):
        route = bridge_common.route_set(
            self.dir, TARGET, "line one\nline two " + "x" * 500)
        self.assertNotIn("\n", route["target_name"])
        self.assertLessEqual(
            len(route["target_name"]),
            bridge_common.ROUTE_NAME_LIMIT)

    def test_provider_is_sanitized(self):
        route = bridge_common.route_set(
            self.dir, TARGET, "WA", provider="whats\napp")
        self.assertNotIn("\n", route["provider"])
        route = bridge_common.route_set(
            self.dir, TARGET, "WA", provider=123)
        self.assertIsNone(route["provider"])

    def test_route_file_shape_is_metadata_only(self):
        bridge_common.route_set(
            self.dir, TARGET, "Study chat", provider="whatsapp",
            list_key=f"{OWNER}:42", now=1000.0)
        raw = self._raw("chat-routing.json")
        self.assertEqual(set(raw), {"route"})
        self.assertEqual(
            set(raw["route"]),
            {"target_chat_id", "target_name", "provider",
             "selected_at", "list_key"})

    def test_set_replaces_previous_route(self):
        bridge_common.route_set(self.dir, TARGET, "One", now=1.0)
        bridge_common.route_set(self.dir, TARGET2, "Two", now=2.0)
        got = bridge_common.route_get(self.dir)
        self.assertEqual(got["target_chat_id"], TARGET2)
        self.assertEqual(got["selected_at"], 2.0)


class TestForwards(ChatAccessCase):
    def _open(self, target=TARGET, key=f"{OWNER}:1", now=1000.0,
              **kw):
        return bridge_common.forward_open(
            self.dir, target, "Chat name", key, now=now, **kw)

    def test_open_creates(self):
        rec, created = self._open(submission_id="sub-1")
        self.assertTrue(created)
        self.assertEqual(rec["status"], "open")
        self.assertEqual(rec["submission_id"], "sub-1")
        self.assertEqual(rec["owner_key"], f"{OWNER}:1")
        self.assertTrue(rec["forward_id"])
        got = bridge_common.forward_open_for(self.dir, TARGET)
        self.assertEqual(got["forward_id"], rec["forward_id"])

    def test_second_open_for_same_target_refused(self):
        first, _ = self._open()
        second, created = self._open(key=f"{OWNER}:2", now=1001.0)
        self.assertFalse(created)
        self.assertEqual(second["forward_id"], first["forward_id"])
        self.assertEqual(second["owner_key"], f"{OWNER}:1")

    def test_open_for_other_target_ok(self):
        self._open()
        _rec, created = self._open(target=TARGET2,
                                   key=f"{OWNER}:2")
        self.assertTrue(created)

    def test_enqueue_promote_close_flow(self):
        first, _ = self._open()
        queued = bridge_common.forward_enqueue(
            self.dir, TARGET, "Chat name", f"{OWNER}:2",
            now=1001.0)
        self.assertEqual(queued["status"], "queued")
        # Promotion is refused while another forward is open.
        self.assertIsNone(bridge_common.forward_mark_sent(
            self.dir, queued["forward_id"], "sub-2", now=1002.0))
        closed = bridge_common.forward_close(
            self.dir, first["forward_id"], "delivered",
            now=1003.0)
        self.assertEqual(closed["status"], "delivered")
        nxt = bridge_common.forward_next_queued(self.dir, TARGET)
        self.assertEqual(nxt["forward_id"], queued["forward_id"])
        sent = bridge_common.forward_mark_sent(
            self.dir, queued["forward_id"], "sub-2", now=1004.0)
        self.assertEqual(sent["status"], "open")
        self.assertEqual(sent["submission_id"], "sub-2")
        self.assertEqual(sent["sent_at"], 1004.0)
        self.assertIsNone(
            bridge_common.forward_next_queued(self.dir, TARGET))

    def test_close_rejects_bad_status_and_unknown(self):
        rec, _ = self._open()
        with self.assertRaises(ValueError):
            bridge_common.forward_close(
                self.dir, rec["forward_id"], "bogus")
        self.assertIsNone(bridge_common.forward_close(
            self.dir, "no-such-id", "delivered"))
        bridge_common.forward_close(
            self.dir, rec["forward_id"], "delivered")
        # A closed forward cannot transition again.
        self.assertIsNone(bridge_common.forward_close(
            self.dir, rec["forward_id"], "failed"))

    def test_list_partitions(self):
        self._open()
        bridge_common.forward_enqueue(
            self.dir, TARGET, "Chat name", f"{OWNER}:2")
        listing = bridge_common.forward_list(self.dir)
        self.assertEqual(len(listing["open"]), 1)
        self.assertEqual(len(listing["queued"]), 1)
        self.assertEqual(listing["open"][0]["target_chat_id"],
                         TARGET)

    def test_expire_stale(self):
        old, _ = self._open(now=1000.0)
        fresh, _ = self._open(target=TARGET2, key=f"{OWNER}:2",
                              now=1000.0 + 3600)
        queued_old = bridge_common.forward_enqueue(
            self.dir, TARGET2, "Chat name", f"{OWNER}:3",
            now=1000.0)
        expired = bridge_common.forward_expire_stale(
            self.dir, now=1000.0 + 25 * 3600)
        expired_ids = {r["forward_id"] for r in expired}
        self.assertIn(old["forward_id"], expired_ids)
        self.assertIn(queued_old["forward_id"], expired_ids)
        self.assertNotIn(fresh["forward_id"], expired_ids)
        self.assertEqual(
            bridge_common.forward_get(
                self.dir, old["forward_id"])["status"],
            "expired")

    def test_note_warned(self):
        rec, _ = self._open()
        self.assertFalse(rec["warned"])
        updated = bridge_common.forward_note_warned(
            self.dir, rec["forward_id"])
        self.assertTrue(updated["warned"])
        self.assertIsNone(bridge_common.forward_note_warned(
            self.dir, "no-such-id"))

    def test_closed_records_pruned_after_retention(self):
        rec, _ = self._open(now=1000.0)
        bridge_common.forward_close(
            self.dir, rec["forward_id"], "delivered", now=1000.0)
        # A write 8 days later prunes the old closed record.
        bridge_common.forward_open(
            self.dir, TARGET2, "Other", f"{OWNER}:9",
            now=1000.0 + 8 * 24 * 3600)
        self.assertIsNone(
            bridge_common.forward_get(self.dir, rec["forward_id"]))
        raw = self._raw("chat-forwards.json")
        self.assertEqual(len(raw["items"]), 1)

    def test_forwards_carry_no_message_text(self):
        self._open()
        bridge_common.forward_enqueue(
            self.dir, TARGET, "Chat name", f"{OWNER}:2")
        raw = self._raw("chat-forwards.json")
        allowed = {"target_chat_id", "target_name", "provider",
                   "owner_key", "submission_id", "sent_at",
                   "queued_at", "status", "warned", "closed_at"}
        for rec in raw["items"].values():
            self.assertLessEqual(set(rec), allowed)
            self.assertNotIn("text", rec)

    def test_corrupt_forwards_file_reads_empty(self):
        path = os.path.join(self.dir, "chat-forwards.json")
        with open(path, "w", encoding="utf-8") as f:
            f.write("[1, 2")
        self.assertEqual(bridge_common.forward_list(self.dir),
                         {"open": [], "queued": []})
        self.assertIsNone(
            bridge_common.forward_open_for(self.dir, TARGET))

    def test_open_rejects_bad_target(self):
        with self.assertRaises(ValueError):
            bridge_common.forward_open(
                self.dir, "", "Name", f"{OWNER}:1")
        with self.assertRaises(ValueError):
            bridge_common.forward_open(
                self.dir, TARGET, "Name", "not a key")


class TestRenamePending(ChatAccessCase):
    def test_set_get_clear(self):
        bridge_common.rename_pending_set(
            self.dir, TARGET, "Old name", now=1000.0)
        got = bridge_common.rename_pending_get(
            self.dir, now=1001.0)
        self.assertEqual(got["target_chat_id"], TARGET)
        self.assertEqual(got["old_name"], "Old name")
        self.assertTrue(bridge_common.rename_pending_clear(
            self.dir))
        self.assertIsNone(bridge_common.rename_pending_get(
            self.dir, now=1001.0))
        self.assertFalse(bridge_common.rename_pending_clear(
            self.dir))

    def test_pending_expires(self):
        bridge_common.rename_pending_set(
            self.dir, TARGET, "Old name", now=1000.0)
        ttl = bridge_common.RENAME_PENDING_TTL_SECS
        self.assertIsNone(bridge_common.rename_pending_get(
            self.dir, now=1000.0 + ttl + 1))

    def test_pending_defaults_to_none(self):
        self.assertIsNone(bridge_common.rename_pending_get(
            self.dir))

    def test_set_rejects_bad_target(self):
        with self.assertRaises(ValueError):
            bridge_common.rename_pending_set(self.dir, "", "Old")


class TestValidateChatName(unittest.TestCase):
    def test_simple_name_ok(self):
        name, error = bridge_common.validate_chat_name(
            "Study chat")
        self.assertEqual((name, error), ("Study chat", None))

    def test_whitespace_collapsed(self):
        name, error = bridge_common.validate_chat_name(
            "  my   new   chat  ")
        self.assertEqual((name, error), ("my new chat", None))

    def test_empty_rejected(self):
        for raw in ("", "   ", None, 42):
            name, error = bridge_common.validate_chat_name(raw)
            self.assertIsNone(name, msg=repr(raw))
            self.assertEqual(error, "empty", msg=repr(raw))

    def test_length_cap(self):
        name, error = bridge_common.validate_chat_name("x" * 80)
        self.assertEqual((name, error), ("x" * 80, None))
        name, error = bridge_common.validate_chat_name("x" * 81)
        self.assertIsNone(name)
        self.assertEqual(error, "too_long")

    def test_control_and_format_chars_rejected(self):
        for raw in ("bad\nname", "bad\tname", "bad​name",
                    "bad\x7fname"):
            name, error = bridge_common.validate_chat_name(raw)
            self.assertIsNone(name, msg=repr(raw))
            self.assertEqual(error, "control_chars",
                             msg=repr(raw))


def _msg(update_id, message_id=None, **overrides):
    msg = {"message_id": message_id or update_id,
           "date": int(time.time()),
           "from": {"id": OWNER, "is_bot": False,
                    "first_name": "Owner"},
           "chat": {"id": OWNER, "type": "private"},
           "text": "hello %d" % update_id}
    msg.update(overrides)
    return {"update_id": update_id, "message": msg}


class TestScanRouteSuppression(unittest.TestCase):
    """While a chat route is active the scan never stamps the
    slim fast lane: a routed message needs the full worker
    path (forwarding uses tools), never the slim sequence."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.inbox = os.path.join(d, "inbox.jsonl")
        self.seen = os.path.join(d, "seen.json")
        self.pending = os.path.join(d, "pending.json")
        self.handled = os.path.join(d, "handled.txt")
        open(self.inbox, "w").close()
        open(self.handled, "w").close()

    def tearDown(self):
        self.tmp.cleanup()

    def _scan(self):
        with open(self.inbox, "a") as f:
            f.write(json.dumps(_msg(1)) + "\n")
        payload, _warnings = scan_inbox.scan(
            self.inbox, self.seen, self.pending, self.handled,
            OWNER, retry_after=600)
        return payload

    def test_baseline_stamps_without_route(self):
        payload = self._scan()
        self.assertEqual(
            payload["new_messages"][0].get("fast_lane"), True)

    def test_route_active_suppresses_stamp(self):
        bridge_common.route_set(self.tmp.name, TARGET, "Chat")
        payload = self._scan()
        entry = payload["new_messages"][0]
        self.assertNotIn("fast_lane", entry)
        self.assertNotIn("prompt", entry)

    def test_rename_pending_suppresses_stamp(self):
        # B1 (round 11): a pending rename is the same trust
        # boundary as an active route — the slim sequence
        # would answer the new-name reply in the wrong place
        # (as small talk) instead of letting the full worker
        # apply the rename.
        bridge_common.rename_pending_set(
            self.tmp.name, TARGET, "Chat")
        payload = self._scan()
        entry = payload["new_messages"][0]
        self.assertNotIn("fast_lane", entry)
        self.assertNotIn("prompt", entry)

    def test_rename_cleared_stamps_again(self):
        bridge_common.rename_pending_set(
            self.tmp.name, TARGET, "Chat")
        bridge_common.rename_pending_clear(self.tmp.name)
        payload = self._scan()
        self.assertEqual(
            payload["new_messages"][0].get("fast_lane"), True)

    def test_route_cleared_stamps_again(self):
        bridge_common.route_set(self.tmp.name, TARGET, "Chat")
        bridge_common.route_clear(self.tmp.name)
        payload = self._scan()
        self.assertEqual(
            payload["new_messages"][0].get("fast_lane"), True)


class TestGroqLaneRouteSuppression(unittest.TestCase):
    """The Groq lane must never answer a message while a chat
    route is active: the message belongs to the destination
    chat, not to the bridge's own quick answerer."""

    def _payload(self):
        return {"kind": "message", "origin": "typed_text",
                "turn_class": "typed", "command_class": "message",
                "chat_type": "private", "chat_id": OWNER,
                "message_id": 42, "text": "a simple question"}

    def test_eligible_without_route(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(
                fast_lane.eligible(self._payload(), d))

    def test_ineligible_while_routed(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.route_set(d, TARGET, "Chat")
            self.assertFalse(
                fast_lane.eligible(self._payload(), d))

    def test_ineligible_while_rename_pending(self):
        # B1 (round 11): a pending rename is the same trust
        # boundary as an active route — the owner's next typed
        # message is the new name, not small talk for the lane.
        with tempfile.TemporaryDirectory() as d:
            bridge_common.rename_pending_set(d, TARGET, "Chat")
            self.assertFalse(
                fast_lane.eligible(self._payload(), d))

    def test_eligible_after_rename_cleared(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.rename_pending_set(d, TARGET, "Chat")
            bridge_common.rename_pending_clear(d)
            self.assertTrue(
                fast_lane.eligible(self._payload(), d))

    def test_eligible_when_rename_expired(self):
        # A stale ask is forgotten, not a permanent block: a
        # pending rename past its TTL must not keep the lane
        # off for messages the owner meant as conversation.
        with tempfile.TemporaryDirectory() as d:
            bridge_common.rename_pending_set(
                d, TARGET, "Chat", now=1000.0)
            self.assertTrue(
                fast_lane.eligible(self._payload(), d))


class TestChatAccessCLI(unittest.TestCase):
    """The helper CLI exposes the state to the worker: a
    route roundtrip and a forward lifecycle through the real
    command line, against a throwaway runtime dir."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.helper = os.path.join(
            os.path.dirname(__file__), "..", "bin", "telegram.py")

    def tearDown(self):
        self.tmp.cleanup()

    def _run(self, *argv):
        proc = subprocess.run(
            [sys.executable, self.helper, *argv,
             "--runtime-dir", self.dir],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, msg=proc.stderr)
        return json.loads(proc.stdout)["result"]

    def test_route_roundtrip(self):
        result = self._run(
            "chat_route_set", "--target-id", TARGET,
            "--target-name", "Study chat")
        self.assertEqual(result["route"]["target_chat_id"],
                         TARGET)
        result = self._run("chat_route_get")
        self.assertEqual(result["route"]["target_name"],
                         "Study chat")
        result = self._run("chat_route_clear")
        self.assertTrue(result["cleared"])
        result = self._run("chat_route_get")
        self.assertIsNone(result["route"])

    def test_route_set_rejects_bad_target(self):
        proc = subprocess.run(
            [sys.executable, self.helper, "chat_route_set",
             "--target-id", "", "--target-name", "X",
             "--runtime-dir", self.dir],
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 1)
        self.assertIsNone(bridge_common.route_get(self.dir))

    def test_forward_lifecycle(self):
        result = self._run(
            "chat_forward_open", "--target-id", TARGET,
            "--target-name", "Chat", "--owner-key",
            f"{OWNER}:1", "--submission-id", "sub-1")
        self.assertTrue(result["created"])
        fid = result["forward"]["forward_id"]
        result = self._run(
            "chat_forward_open", "--target-id", TARGET,
            "--target-name", "Chat", "--owner-key",
            f"{OWNER}:2")
        self.assertFalse(result["created"])
        result = self._run("chat_forward_list")
        self.assertEqual(len(result["open"]), 1)
        result = self._run(
            "chat_forward_close", fid, "--status", "delivered")
        self.assertEqual(result["forward"]["status"],
                         "delivered")
        result = self._run("chat_forward_list")
        self.assertEqual(result["open"], [])

    def test_rename_pending_and_name_validate(self):
        result = self._run(
            "chat_rename_pending_set", "--target-id", TARGET,
            "--old-name", "Old name")
        self.assertEqual(result["pending"]["target_chat_id"],
                         TARGET)
        result = self._run("chat_rename_pending_get")
        self.assertEqual(result["pending"]["old_name"],
                         "Old name")
        result = self._run(
            "chat_name_validate", "--name", "  my   chat ")
        self.assertEqual(result, {"ok": True, "name": "my chat"})
        result = self._run("chat_name_validate", "--name", "")
        self.assertEqual(result["ok"], False)
        result = self._run("chat_rename_pending_clear")
        self.assertTrue(result["cleared"])

    def test_rename_record_appends_audit(self):
        telegram.chat_rename_record(
            TARGET, "Old name", "New name",
            runtime_dir=self.dir, now=1000.0)
        telegram.chat_rename_record(
            TARGET, "New name", "Third name",
            runtime_dir=self.dir, now=1001.0)
        path = os.path.join(self.dir, "chat-renames.jsonl")
        with open(path, encoding="utf-8") as f:
            lines = [json.loads(line) for line in f if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["old_name"], "Old name")
        self.assertEqual(lines[0]["new_name"], "New name")
        self.assertEqual(lines[1]["old_name"], "New name")
        self.assertEqual(lines[0]["target_chat_id"], TARGET)


if __name__ == "__main__":
    unittest.main()
