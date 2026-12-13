"""Tests for the approvals mirror and the gate hardening
(approvals design, phases 1-3): the /approvals read-only gate
entry, the runtime/approvals-mirror.json mapping, the
mirror_notify/mirror_resolve worker flow, and the W2/W3/W5
hardening of ui_put/confirm_begin (the confirm audit log,
two-step sensitive confirmations, simultaneous
confirm_begin). The approval_action kind was deferred in the
Claude re-review (N5): it had no producer and no consumer,
so it has no executable path any more — see
test_approval_action_kind_is_deferred.

Privacy: every id in this file is fake (owner 111111111).
Network calls are never made: send/edit are injected fakes.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from contextlib import redirect_stderr, redirect_stdout
import io
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "poller"))
import bridge_common  # noqa: E402
import telegram  # noqa: E402

OWNER = 111111111


def _typed_source(d, message_id=11):
    """A runtime dir whose inbox holds one typed owner
    message, plus the source key naming it (the ui_put
    confirm prerequisite)."""
    with open(os.path.join(d, "config.json"), "w") as fh:
        json.dump({"chat_id": OWNER}, fh)
    typed = {"update_id": 2, "message": {
        "message_id": message_id, "date": 1001,
        "from": {"id": OWNER},
        "chat": {"id": OWNER, "type": "private"},
        "text": "remind me"}}
    with open(os.path.join(d, "inbox.jsonl"), "w") as fh:
        fh.write(json.dumps(typed) + "\n")
    return f"{OWNER}:{message_id}"


def _owner_runtime(d):
    with open(os.path.join(d, "config.json"), "w") as fh:
        json.dump({"chat_id": OWNER}, fh)


class TestApprovalsGate(unittest.TestCase):
    def test_approvals_is_read_only_command(self):
        command, _args, command_class, gate = \
            bridge_common.parse_typed_command("/approvals")
        self.assertEqual(command, "approvals")
        self.assertEqual(command_class, "command")
        self.assertEqual(gate, "read_only")

    def test_approvals_runs_in_locked_mode(self):
        _command, _args, command_class, gate = \
            bridge_common.parse_typed_command("/approvals",
                                              locked=True)
        self.assertEqual(command_class, "command")
        self.assertEqual(gate, "read_only")

    def test_approvals_classified_from_update(self):
        update = {"update_id": 5, "message": {
            "message_id": 7, "date": 1000,
            "from": {"id": OWNER},
            "chat": {"id": OWNER, "type": "private"},
            "text": "/approvals"}}
        kind, payload = bridge_common.classify(update, OWNER)
        self.assertEqual(kind, "message")
        self.assertEqual(payload["parsed_command"], "approvals")
        self.assertEqual(payload["gate_class"], "read_only")

    def test_sensitive_command_class(self):
        # B2: sensitivity is decided on the normalized name,
        # so a spelling variant ("/done", "Done") is
        # sensitive exactly like "done" — it must never
        # depend on payload shape. B2-residual: the matcher
        # folds NFKC, format characters, arguments, @bot,
        # trailing punctuation and separators, so every
        # spelling in the probe table is sensitive too —
        # except "cancel reminder": its first token is
        # "cancel", which is no command, so the matcher
        # cannot fold it to "cancelreminder" — the
        # allow-list refuses it instead (fail-closed either
        # way; see test_unknown_confirm_command_is_refused).
        for variant in ("done", "/done", "Done", "DONE",
                        " done ", "//done", "/ /done",
                        "done f-1", "/done extra args",
                        "done@mybot", "/done@mybot",
                        "/done@Shwihsjsbot", "done:", "done/",
                        "\uff24\uff2f\uff2e\uff25",
                        "\uff44\uff4f\uff4e\uff45",
                        "do\u200bne", "do\u200cne", "d-o-n-e",
                        "cancelreminder",
                        "/cancelreminder", "CancelReminder",
                        "cancel_reminder",
                        "cancel-reminder", "Cancel-Reminder",
                        "cancelreminder f-1",
                        "\uff23\uff21\uff2e\uff23\uff25"
                        "\uff2c\uff32\uff25\uff2d\uff29"
                        "\uff2e\uff24\uff25\uff32"):
            self.assertTrue(
                bridge_common.command_is_sensitive(variant),
                variant)
        for other in ("remind", "/remind", "note", "progress",
                      "approvals", "bogus", "", "donenow",
                      "done-now", "cancel", "cancel reminder",
                      "done!", "done:3",
                      None, 123, ["done"], {"command": "done"}):
            self.assertFalse(
                bridge_common.command_is_sensitive(other), other)

    def test_normalize_command_name(self):
        # B2-residual: every spelling of a command folds to
        # the one canonical name. "cancel reminder" folds
        # only to its first token "cancel": the space ends
        # the command and starts the argument, so the
        # allow-list — not the matcher — is what stops it.
        cases = [
            ("done", "done"),
            ("/done", "done"),
            ("Done", "done"),
            ("DONE", "done"),
            (" done ", "done"),
            ("//done", "done"),
            ("/ /done", "done"),
            ("done f-1", "done"),
            ("/done extra args", "done"),
            ("done@mybot", "done"),
            ("/done@mybot", "done"),
            ("/done@Shwihsjsbot", "done"),
            ("done:", "done"),
            ("done/", "done"),
            ("\uff24\uff2f\uff2e\uff25", "done"),
            ("\uff44\uff4f\uff4e\uff45", "done"),
            ("do\u200bne", "done"),
            ("do\u200cne", "done"),
            ("d-o-n-e", "done"),
            ("cancelreminder", "cancelreminder"),
            ("cancel-reminder", "cancelreminder"),
            ("cancel_reminder", "cancelreminder"),
            ("cancel reminder", "cancel"),
            ("Cancel-Reminder", "cancelreminder"),
            ("\uff23\uff21\uff2e\uff23\uff25"
             "\uff2c\uff32\uff25\uff2d\uff29"
             "\uff2e\uff24\uff25\uff32", "cancelreminder"),
            ("note", "note"),
            ("/note", "note"),
            ("note@bot", "note"),
            ("note extra", "note"),
            ("donenow", "donenow"),
            ("done-now", "donenow"),
            ("", None),
            ("   ", None),
            ("/", None),
            (None, None),
            (123, None),
            (["done"], None),
            ({"command": "done"}, None),
        ]
        for raw, expected in cases:
            self.assertEqual(
                bridge_common.normalize_command_name(raw),
                expected, repr(raw))

def _telegram_http_error(description, code=400, msg="Bad Request"):
    """A real Telegram-shaped HTTPError: str() is only
    'HTTP Error 400: Bad Request' — the description lives in
    the body, exactly as in production (round-4 review
    item 1: a RuntimeError carrying the phrase in its
    message does NOT reproduce this)."""
    body = json.dumps({
        "ok": False, "error_code": code,
        "description": msg + ": " + description,
    }).encode()
    return urllib.error.HTTPError(
        "https://api.telegram.org/botX/editMessageText",
        code, msg, {}, io.BytesIO(body))


class TestMirrorState(unittest.TestCase):
    def test_record_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            item, created = bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, 555, "send email",
                "example.com", "2026-12-03T10:00:00", now=1000.0)
            self.assertTrue(created)
            self.assertEqual(item["status"], "pending")
            again, created2 = bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, 556, "send email",
                "example.com", "2026-12-03T10:00:00", now=1001.0)
            self.assertFalse(created2)
            self.assertEqual(again["message_id"], 555)
            items = bridge_common.load_approvals_mirror(d)["items"]
            self.assertEqual(list(items), ["appr-1"])

    def test_claim_first_fill_and_discard(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, None, "open site",
                "example.com", None, now=1000.0)
            filled = bridge_common.mirror_set_message_id(
                d, "appr-1", 777, now=1001.0)
            self.assertEqual(filled["message_id"], 777)
            # The mapping is never silently re-pointed.
            self.assertIsNone(bridge_common.mirror_set_message_id(
                d, "appr-1", 778, now=1002.0))
            # A record with a message cannot be discarded.
            self.assertFalse(bridge_common.mirror_discard(
                d, "appr-1"))
            bridge_common.mirror_record_pending(
                d, "appr-2", OWNER, None, "open site",
                "example.com", None, now=1003.0)
            self.assertTrue(bridge_common.mirror_discard(
                d, "appr-2"))
            self.assertIsNone(bridge_common.mirror_get(d, "appr-2"))

    def test_resolve_transitions_exactly_once(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, 555, "send email",
                "example.com", None, now=1000.0)
            updated = bridge_common.mirror_mark_resolved(
                d, "appr-1", "allowed", now=2000.0)
            self.assertEqual(updated["status"], "allowed")
            self.assertEqual(updated["resolved_at"], 2000.0)
            self.assertIsNone(bridge_common.mirror_mark_resolved(
                d, "appr-1", "denied", now=2001.0))
            self.assertIsNone(bridge_common.mirror_mark_resolved(
                d, "appr-missing", "allowed", now=2001.0))
            with self.assertRaises(ValueError):
                bridge_common.mirror_mark_resolved(
                    d, "appr-1", "pending", now=2002.0)
            self.assertEqual(
                bridge_common.mirror_pending_items(d), [])

    def test_pending_items_and_note_checked(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, 555, "send email",
                "example.com", None, now=1000.0)
            pending = bridge_common.mirror_pending_items(d)
            self.assertEqual(len(pending), 1)
            self.assertEqual(pending[0]["approval_id"], "appr-1")
            checked = bridge_common.mirror_note_checked(
                d, "appr-1", now=1500.0)
            self.assertEqual(checked["last_checked"], 1500.0)

    def test_prune_drops_old_resolved_keeps_pending(self):
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, 555, "send email",
                "example.com", None, now=1000.0)
            bridge_common.mirror_mark_resolved(
                d, "appr-old", "expired", now=1000.0)
            bridge_common.mirror_record_pending(
                d, "appr-open", OWNER, 556, "open site",
                "example.com", None, now=1000.0)
            later = 1000.0 + 8 * 24 * 3600
            removed = bridge_common.prune_approvals_mirror(
                d, now=later)
            self.assertEqual(removed, 1)
            items = bridge_common.load_approvals_mirror(d)["items"]
            self.assertEqual(list(items), ["appr-open"])

    def test_sweep_orphans_drops_old_claims_only(self):
        # N2: a claim-first record whose send never completed
        # (no message id) blocks mirror_notify with
        # already_mirrored forever. The sweep drops claims
        # older than a few minutes so a later cycle retries.
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, None, "send email",
                "example.com", None, now=1000.0)
            bridge_common.mirror_record_pending(
                d, "appr-young", OWNER, None, "open site",
                "example.com", None, now=1300.0)
            bridge_common.mirror_record_pending(
                d, "appr-sent", OWNER, 555, "send email",
                "example.com", None, now=1000.0)
            self.assertEqual(
                bridge_common.MIRROR_ORPHAN_MAX_AGE_SECS, 300)
            swept = bridge_common.mirror_sweep_orphans(
                d, now=1301.0)
            self.assertEqual(swept, ["appr-old"])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-young"))
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-sent"))
            self.assertIsNone(bridge_common.mirror_get(d, "appr-old"))
            # A later cycle can notify the swept approval
            # again from scratch.
            item, created = bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, None, "send email",
                "example.com", None, now=1302.0)
            self.assertTrue(created)
            # Nothing stale left: the sweep is a no-op.
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(d, now=1303.0),
                [])

    def test_sweep_has_a_minimum_age(self):
        # A --max-age-secs of 0 (or any value under a
        # minute) must not sweep claims that may still be
        # in flight: a send takes at most the 30-second
        # HTTP timeout.
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-young", OWNER, None, "send email",
                "example.com", None, now=1000.0)
            bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, None, "open site",
                "example.com", None, now=1000.0)
            self.assertEqual(
                bridge_common.MIRROR_SWEEP_MIN_AGE_SECS, 60)
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(
                    d, max_age_secs=0, now=1010.0), [])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-young"))
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(
                    d, max_age_secs=0, now=1400.0),
                ["appr-old", "appr-young"])

    def test_sweep_nan_and_infinite_age_keep_fresh_claims(self):
        # A NaN --max-age-secs must not defeat the floor:
        # max(float("nan"), 60) is nan, so the old code
        # swept claims that might still be in flight. An
        # infinite age sweeps nothing at all.
        with tempfile.TemporaryDirectory() as d:
            bridge_common.mirror_record_pending(
                d, "appr-young", OWNER, None, "send email",
                "example.com", None, now=1000.0)
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(
                    d, max_age_secs=float("nan"), now=1010.0), [])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-young"))
            # The floor still applies to NaN: old enough
            # claims are swept.
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(
                    d, max_age_secs=float("nan"), now=1400.0),
                ["appr-young"])
            bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, None, "open site",
                "example.com", None, now=1000.0)
            self.assertEqual(
                bridge_common.mirror_sweep_orphans(
                    d, max_age_secs=float("inf"), now=99999.0),
                [])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-old"))

    def test_sanitizer_drops_format_characters(self):
        # Bidi overrides (U+202E) and zero-width characters
        # must not survive into a notification field, where
        # they could visually forge the target.
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "a\u202eb", 40), "ab")
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "a\u200bb", 40), "ab")
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "example.com\u202e", 120), "example.com")
        # A format character between newlines must not
        # leave a double space: Cf is dropped before
        # whitespace is collapsed.
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "a\n\u200b\nb", 40), "a b")
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "a \u200b b", 40), "a b")
        # Ordinary text (including Persian) is untouched.
        self.assertEqual(
            bridge_common.sanitize_mirror_field(
                "ارسال ایمیل", 40), "ارسال ایمیل")

    def test_record_sanitizes_stored_fields(self):
        # N3: the stored mapping holds the same cleaned
        # values the message shows — a forged line never
        # reaches storage either.
        with tempfile.TemporaryDirectory() as d:
            item, _created = bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, 555,
                "send email\nStatus: allowed", "example.com\nx",
                "2026-12-03T10:00:00", now=1000.0)
            self.assertEqual(item["kind"],
                             "send email Status: allowed")
            self.assertEqual(item["target"], "example.com x")
            long_item, _ = bridge_common.mirror_record_pending(
                d, "appr-2", OWNER, 556, "k" * 5000, "t" * 5000,
                None, now=1001.0)
            self.assertEqual(len(long_item["kind"]), 40)
            self.assertEqual(len(long_item["target"]), 120)

    def test_corrupt_mirror_reads_empty(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(
                    d, "approvals-mirror.json"), "w") as fh:
                fh.write("{not json")
            self.assertEqual(bridge_common.load_approvals_mirror(d),
                             {"items": {}})


class TestMirrorFlow(unittest.TestCase):
    def _send_ok(self, calls, message_id=555):
        def send(chat_id, text):
            calls.append((chat_id, text))
            return [{"ok": True, "result": {"message_id": message_id}}]
        return send

    def test_format_pending_minimal_with_notice(self):
        with tempfile.TemporaryDirectory() as d:
            text = telegram.format_approval_pending(
                "ارسال ایمیل", "example.com", "10:24", runtime_dir=d)
            self.assertIn("⏳ یه تأیید منتظر تصمیمه", text)
            self.assertIn("<b>کار:</b> ارسال ایمیل", text)
            self.assertIn("<b>مقصد:</b> example.com", text)
            self.assertIn("<b>زمان درخواست:</b> 10:24", text)
            # The fixed honest notice (design 3-2), verbatim
            # from the locale.
            notice = bridge_common.get_string(
                "approvals_notice", runtime_dir=d)
            self.assertIn(notice, text)
            self.assertIn("از تلگرام نمی‌شه تصمیم گرفت", text)

    def test_format_pending_sanitizes_free_fields(self):
        # N3: kind/target/time are free-form caller input —
        # a newline used to forge a fake line such as
        # "Status: ..." inside the notification, and a
        # 5000-character value pushed the fixed notice out
        # of the message. Fields collapse to one capped line.
        with tempfile.TemporaryDirectory() as d:
            evil_kind = "send email\nStatus: allowed\n" + "x" * 5000
            evil_target = ("example.com\nStatus: denied\n\x00\x07"
                           + "y" * 5000)
            evil_time = "10:24\nStatus: expired\n" + "z" * 5000
            result = telegram.format_approval_pending(
                evil_kind, evil_target, evil_time, runtime_dir=d)
            # No field can forge its own line: the real
            # status line is the only line with that label.
            self.assertEqual(result.count("\n\u0648\u0636\u0639\u06cc\u062a: "), 1)
            self.assertNotIn("\nStatus: ", result)
            # The newline becomes a space, not a glue: the
            # words stay separate (this is what the
            # whitespace-collapse mutation removes).
            self.assertIn("<b>کار:</b> send email Status: allowed",
                          result)
            self.assertNotIn("\x00", result)
            self.assertNotIn("\x07", result)
            notice = bridge_common.get_string(
                "approvals_notice", runtime_dir=d)
            self.assertIn(notice, result)
            self.assertLess(len(result), 600)
            # Caps are pinned: kind 40, target 120, time 20.
            self.assertEqual(
                bridge_common.MIRROR_FIELD_LIMITS,
                {"kind": 40, "target": 120, "time": 20})

    def test_format_pending_omits_missing_fields(self):
        with tempfile.TemporaryDirectory() as d:
            text = telegram.format_approval_pending(
                "باز کردن سایت", None, None, runtime_dir=d)
            self.assertNotIn("مقصد:", text)
            self.assertNotIn("زمان درخواست:", text)
            self.assertIn("<b>کار:</b> باز کردن سایت", text)

    def test_format_resolved_lines(self):
        with tempfile.TemporaryDirectory() as d:
            item = {"kind": "ارسال ایمیل", "target": "example.com"}
            for status, marker in (
                    ("allowed", "تصمیم گرفته شد: تأیید"),
                    ("denied", "تصمیم گرفته شد: رد"),
                    ("expired", "مهلتش تموم شد"),
                    ("unknown", "نامشخص")):
                text = telegram.format_approval_resolved(
                    item, status, time_text="10:30", runtime_dir=d)
                self.assertIn(marker, text)
                self.assertIn("<b>مقصد:</b> example.com", text)
            with self.assertRaises(ValueError):
                telegram.format_approval_resolved(
                    item, "pending", runtime_dir=d)

    def test_format_pending_is_html_and_escapes_values(self):
        # Rich text everywhere: the mirror text is Telegram
        # HTML — bold title and labels — and a free-form value
        # can never inject markup of its own.
        with tempfile.TemporaryDirectory() as d:
            text = telegram.format_approval_pending(
                'run <b>rm</b> & "x"', "a<b>.com", "10:24",
                runtime_dir=d)
            self.assertTrue(text.startswith("<b>⏳"))
            self.assertIn("<b>کار:</b>", text)
            self.assertIn("&lt;b&gt;rm&lt;/b&gt; &amp;", text)
            self.assertNotIn("<b>rm</b>", text)
            self.assertIn("<b>مقصد:</b> a&lt;b&gt;.com", text)

    def test_format_resolved_is_html_and_escapes_values(self):
        with tempfile.TemporaryDirectory() as d:
            item = {"kind": "send <i>mail</i>", "target": "x&y"}
            text = telegram.format_approval_resolved(
                item, "allowed", time_text="10:30", runtime_dir=d)
            self.assertTrue(text.startswith("<b>✅"))
            self.assertIn("send &lt;i&gt;mail&lt;/i&gt;", text)
            self.assertIn("<b>مقصد:</b> x&amp;y", text)

    def test_notify_default_send_is_html(self):
        # With no injected send_fn, the mirror sends through
        # send_text with parse_mode=HTML.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            calls = []

            def fake_send(chat_id, text, **kwargs):
                calls.append((chat_id, text, kwargs))
                return [{"ok": True,
                         "result": {"message_id": 555}}]

            with mock.patch.object(telegram, "send_text",
                                   fake_send):
                result = telegram.mirror_notify(
                    "appr-1", kind_label="send email",
                    target="example.com", time_text="10:00",
                    runtime_dir=d, now=1000.0)
            self.assertTrue(result["sent"])
            self.assertTrue(result["mapped"])
            self.assertEqual(calls[0][2].get("parse_mode"),
                             "HTML")
            self.assertIn("<b>", calls[0][1])

    def test_resolve_default_edit_is_html(self):
        # With no injected edit_fn, the mirror edits through
        # edit_text with parse_mode=HTML.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", time_text="10:00",
                runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            edits = []

            def fake_edit(chat_id, message_id, text, **kwargs):
                edits.append((chat_id, message_id, text, kwargs))
                return {"ok": True}

            with mock.patch.object(telegram, "edit_text",
                                   fake_edit):
                result = telegram.mirror_resolve(
                    "appr-1", "allowed", time_text="10:30",
                    runtime_dir=d, now=2000.0)
            self.assertTrue(result["updated"])
            self.assertEqual(edits[0][3].get("parse_mode"),
                             "HTML")
            self.assertIn("<b>", edits[0][2])

    def test_notify_sends_once_and_records(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            calls = []
            result = telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com",
                requested_at="2026-12-03T10:00:00",
                time_text="10:00", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok(calls))
            self.assertTrue(result["sent"])
            self.assertTrue(result["mapped"])
            self.assertEqual(result["message_id"], 555)
            self.assertEqual(calls[0][0], OWNER)
            item = bridge_common.mirror_get(d, "appr-1")
            self.assertEqual(item["message_id"], 555)
            self.assertEqual(item["status"], "pending")
            again = telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1001.0,
                send_fn=self._send_ok(calls))
            self.assertFalse(again["sent"])
            self.assertEqual(again["reason"], "already_mirrored")
            self.assertEqual(len(calls), 1)

    def test_notify_reports_mapping_swept(self):
        # A sweep racing the send: the claim is gone when
        # the message id is recorded, so the message exists
        # but the mapping does not. mirror_notify must say
        # sent with mapped False, not claim a mapping.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)

            def send_and_sweep(chat_id, text):
                bridge_common.mirror_discard(d, "appr-1")
                return [{"ok": True,
                         "result": {"message_id": 555}}]

            result = telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=send_and_sweep)
            self.assertTrue(result["sent"])
            self.assertFalse(result["mapped"])
            self.assertEqual(result["reason"], "mapping_swept")
            self.assertEqual(result["message_id"], 555)
            self.assertIsNone(bridge_common.mirror_get(d, "appr-1"))
            # The next cycle can notify again from scratch.
            calls = []
            again = telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1001.0,
                send_fn=self._send_ok(calls))
            self.assertTrue(again["sent"])
            self.assertTrue(again["mapped"])

    def test_notify_send_failure_discards_claim(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)

            def boom(chat_id, text):
                raise RuntimeError("network down")

            result = telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=boom)
            self.assertFalse(result["sent"])
            self.assertEqual(result["reason"], "send_failed")
            self.assertIsNone(bridge_common.mirror_get(d, "appr-1"))

    def test_notify_refuses_non_owner_chat(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            with self.assertRaises(ValueError):
                telegram.mirror_notify(
                    "appr-1", chat_id=999999999, runtime_dir=d,
                    now=1000.0, send_fn=self._send_ok([]))

    def test_resolve_edits_then_records(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            edits = []

            def edit(chat_id, message_id, text):
                edits.append((chat_id, message_id, text))
                return {"ok": True}

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0, edit_fn=edit)
            self.assertTrue(result["updated"])
            self.assertEqual(edits[0][0], OWNER)
            self.assertEqual(edits[0][1], 555)
            self.assertIn("تصمیم گرفته شد: تأیید", edits[0][2])
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "allowed")
            again = telegram.mirror_resolve(
                "appr-1", "denied", runtime_dir=d, now=2001.0,
                edit_fn=edit)
            self.assertFalse(again["updated"])
            self.assertEqual(again["reason"], "already_resolved")
            self.assertEqual(len(edits), 1)

    def test_resolve_unknown_and_edit_failure(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            missing = telegram.mirror_resolve(
                "appr-nope", "allowed", runtime_dir=d, now=1000.0,
                edit_fn=lambda *a: {"ok": True})
            self.assertEqual(missing["reason"], "unknown_approval")
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def boom(chat_id, message_id, text):
                raise RuntimeError("edit failed")

            result = telegram.mirror_resolve(
                "appr-1", "expired", runtime_dir=d, now=2000.0,
                edit_fn=boom)
            self.assertFalse(result["updated"])
            self.assertEqual(result["reason"], "edit_failed")
            # Still pending: the next cycle retries the edit.
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "pending")

    def test_concurrent_resolve_message_matches_stored_status(self):
        # N1: two overlapping resolves with different
        # statuses used to leave the message showing the
        # loser's status while the stored state held the
        # winner's. The loser re-edits to the winning text.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            edits = []
            barrier = threading.Barrier(2)

            def edit(chat_id, message_id, text):
                edits.append(text)
                if len(edits) <= 2:
                    barrier.wait(timeout=10)
                return {"ok": True}

            results = []

            def resolve(status, time_text):
                results.append(telegram.mirror_resolve(
                    "appr-1", status, time_text=time_text,
                    runtime_dir=d, now=2000.0, edit_fn=edit))

            threads = [threading.Thread(
                           target=resolve, args=("allowed", "10:30")),
                       threading.Thread(
                           target=resolve, args=("denied", "10:31"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            stored = bridge_common.mirror_get(d, "appr-1")
            self.assertEqual(len(edits), 3)
            self.assertTrue(any(r["updated"] for r in results))
            self.assertTrue(any(r.get("reason") == "already_resolved"
                                for r in results))
            # The last edit carries the stored status, not
            # the loser's — and the winner's decision time.
            marker = {"allowed": "تصمیم گرفته شد: تأیید",
                      "denied": "تصمیم گرفته شد: رد"}[stored["status"]]
            self.assertIn(marker, edits[-1])
            loser_marker = {"allowed": "تصمیم گرفته شد: رد",
                            "denied": "تصمیم گرفته شد: تأیید"
                            }[stored["status"]]
            self.assertNotIn(loser_marker, edits[-1])
            self.assertIn(stored["decision_time_text"], edits[-1])

    def test_loser_reedit_failure_flagged_and_retried(self):
        # A loser whose re-edit to the winning status fails
        # is flagged needs_reconcile; a later cycle retries
        # the edit through mirror_resolve and clears it —
        # the mismatch must not stand forever.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            edits = []
            barrier = threading.Barrier(2)

            def edit(chat_id, message_id, text):
                edits.append(text)
                if len(edits) <= 2:
                    barrier.wait(timeout=10)
                if len(edits) == 3:
                    raise RuntimeError("edit failed")
                return {"ok": True}

            results = []

            def resolve(status, time_text):
                results.append(telegram.mirror_resolve(
                    "appr-1", status, time_text=time_text,
                    runtime_dir=d, now=2000.0, edit_fn=edit))

            threads = [threading.Thread(
                           target=resolve, args=("allowed", "10:30")),
                       threading.Thread(
                           target=resolve, args=("denied", "10:31"))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            stored = bridge_common.mirror_get(d, "appr-1")
            self.assertTrue(any(r["updated"] for r in results))
            loser = [r for r in results
                     if r.get("reason") == "already_resolved"][0]
            self.assertIn("reconcile_error", loser)
            self.assertTrue(stored.get("needs_reconcile"))
            # The next cycle retries the edit and clears it.
            retried = []

            def edit_ok(chat_id, message_id, text):
                retried.append(text)
                return {"ok": True}

            retry = telegram.mirror_resolve(
                "appr-1", stored["status"], time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_ok)
            self.assertTrue(retry.get("reconciled"))
            self.assertTrue(retry["edited"])
            marker = {"allowed": "تصمیم گرفته شد: تأیید",
                      "denied": "تصمیم گرفته شد: رد"
                      }[stored["status"]]
            self.assertIn(marker, retried[0])
            self.assertNotIn(
                "needs_reconcile",
                bridge_common.mirror_get(d, "appr-1"))

    def test_edit_failure_after_concurrent_resolve_reconciles(self):
        # The edit fails, but a concurrent winner resolved
        # the item while the edit was in flight: the call
        # must not report edit_failed — it reconciles to
        # the stored outcome instead.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            state = {"resolved": False}

            def edit(chat_id, message_id, text):
                if not state["resolved"]:
                    # The winner resolves while this edit is
                    # in flight.
                    bridge_common.mirror_mark_resolved(
                        d, "appr-1", "allowed",
                        time_text="10:30", now=2000.0)
                    state["resolved"] = True
                raise RuntimeError("timeout")

            result = telegram.mirror_resolve(
                "appr-1", "denied", runtime_dir=d, now=2000.0,
                edit_fn=edit)
            self.assertEqual(result["reason"], "already_resolved")
            self.assertIn("reconcile_error", result)
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "allowed")
            self.assertTrue(
                bridge_common.mirror_get(
                    d, "appr-1").get("needs_reconcile"))
            # A retry with a working edit clears the flag.
            edits = []

            def edit_ok(chat_id, message_id, text):
                edits.append(text)
                return {"ok": True}

            retry = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_ok)
            self.assertTrue(retry.get("reconciled"))
            self.assertTrue(retry["edited"])
            self.assertIn("تصمیم گرفته شد: تأیید", edits[0])
            self.assertNotIn(
                "needs_reconcile",
                bridge_common.mirror_get(d, "appr-1"))

    def _resolved_flagged_item(self, d):
        # A resolved item whose message still shows the
        # wrong text: the setup for the flagged-retry
        # paths, without racing two resolves.
        bridge_common.mirror_record_pending(
            d, "appr-1", OWNER, 555, "send email",
            "example.com", None, now=1000.0)
        bridge_common.mirror_mark_resolved(
            d, "appr-1", "allowed", time_text="10:30",
            now=2000.0)
        bridge_common.mirror_mark_needs_reconcile(
            d, "appr-1", now=2000.0)

    def test_flagged_reconcile_gives_up_on_deleted_message(self):
        # A flagged re-edit whose message is gone for good
        # must clear the flag: no later cycle can ever
        # reconcile a deleted message, so retrying it on
        # every cycle until the 7-day prune is pure waste.
        with tempfile.TemporaryDirectory() as d:
            self._resolved_flagged_item(d)
            calls = []

            def edit_gone(chat_id, message_id, text):
                calls.append((chat_id, message_id))
                raise RuntimeError("message to edit not found")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_gone)
            self.assertFalse(result["edited"])
            self.assertTrue(result.get("reconcile_abandoned"))
            self.assertNotIn(
                "needs_reconcile",
                bridge_common.mirror_get(d, "appr-1"))
            # A later cycle does not retry it again.
            again = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2002.0, edit_fn=edit_gone)
            self.assertEqual(again["reason"], "already_resolved")
            self.assertFalse(again["edited"])
            self.assertNotIn("reconcile_abandoned", again)
            self.assertEqual(len(calls), 1)

    def test_flagged_reconcile_keeps_flag_on_transient_failure(
            self):
        # A transient edit failure keeps the flag: the next
        # cycle must still retry it — only a "gone" error
        # gives up.
        with tempfile.TemporaryDirectory() as d:
            self._resolved_flagged_item(d)
            calls = []

            def edit_timeout(chat_id, message_id, text):
                calls.append(text)
                raise RuntimeError("timeout")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_timeout)
            self.assertFalse(result["edited"])
            self.assertNotIn("reconcile_abandoned", result)
            self.assertIn("reconcile_error", result)
            self.assertTrue(
                bridge_common.mirror_get(
                    d, "appr-1").get("needs_reconcile"))
            # The next cycle retries it.
            retry = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2002.0, edit_fn=edit_timeout)
            self.assertFalse(retry["edited"])
            self.assertEqual(len(calls), 2)

    def test_flagged_reconcile_gives_up_on_http_error_body(
            self):
        # Round-4 review item 1: a real Telegram edit
        # failure raises HTTPError whose str() is only
        # 'HTTP Error 400: Bad Request' — the 'message to
        # edit not found' description lives in the body.
        # The classifier must read the body, or the flag is
        # never cleared in production and the item is
        # retried on every cycle until the 7-day prune.
        with tempfile.TemporaryDirectory() as d:
            self._resolved_flagged_item(d)
            calls = []

            def edit_gone(chat_id, message_id, text):
                calls.append((chat_id, message_id))
                raise _telegram_http_error(
                    "message to edit not found")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_gone)
            self.assertFalse(result["edited"])
            self.assertTrue(result.get("reconcile_abandoned"))
            self.assertIn("message to edit not found",
                          result.get("reconcile_error", ""))
            self.assertNotIn(
                "needs_reconcile",
                bridge_common.mirror_get(d, "appr-1"))
            # A later cycle does not retry it again.
            again = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2002.0, edit_fn=edit_gone)
            self.assertEqual(again["reason"], "already_resolved")
            self.assertFalse(again["edited"])
            self.assertNotIn("reconcile_abandoned", again)
            self.assertEqual(len(calls), 1)

    def test_flagged_reconcile_keeps_flag_on_non_gone_http_error_body(  # noqa: E501
            self):
        # The classifier must not over-match: an HTTPError
        # whose body names a different failure keeps the
        # flag, and the next cycle retries it.
        with tempfile.TemporaryDirectory() as d:
            self._resolved_flagged_item(d)
            calls = []

            def edit_other(chat_id, message_id, text):
                calls.append(text)
                raise _telegram_http_error("chat not found")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2001.0, edit_fn=edit_other)
            self.assertFalse(result["edited"])
            self.assertNotIn("reconcile_abandoned", result)
            self.assertIn("reconcile_error", result)
            self.assertTrue(
                bridge_common.mirror_get(
                    d, "appr-1").get("needs_reconcile"))
            retry = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2002.0, edit_fn=edit_other)
            self.assertFalse(retry["edited"])
            self.assertEqual(len(calls), 2)

    def test_resolve_orphan_reports_not_edited(self):
        # N2: resolving a claim that never got a message id
        # records the outcome but edits nothing — the result
        # must say so (edited: false), not claim an edit.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            bridge_common.mirror_record_pending(
                d, "appr-1", OWNER, None, "send email",
                "example.com", None, now=1000.0)
            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0,
                edit_fn=lambda *a: (_ for _ in ()).throw(
                    AssertionError("no message to edit")))
            self.assertTrue(result["updated"])
            self.assertFalse(result["edited"])
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "allowed")

    def test_cli_approvals_format_sanitizes(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["approvals_format",
                               "--kind-label",
                               "send email\nStatus: allowed",
                               "--target", "example.com",
                               "--time-text", "10:00",
                               "--runtime-dir", d])
            result = json.loads(out.getvalue())["result"]["text"]
            self.assertNotIn("\nStatus: allowed", result)
            self.assertIn("<b>کار:</b> send email Status: allowed",
                          result)

    def test_cli_mirror_sweep(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            bridge_common.mirror_record_pending(
                d, "appr-old", OWNER, None, "send email",
                "example.com", None, now=1000.0)
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["mirror_sweep", "--runtime-dir", d,
                               "--max-age-secs", "60"])
            data = json.loads(out.getvalue())
            self.assertEqual(data["result"]["swept"], ["appr-old"])
            self.assertIsNone(
                bridge_common.mirror_get(d, "appr-old"))

    def test_cli_mirror_sweep_zero_age_keeps_fresh_claim(self):
        # The sweep floor applies through the CLI too: a
        # --max-age-secs of 0 cannot sweep a claim recorded
        # moments ago.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            bridge_common.mirror_record_pending(
                d, "appr-fresh", OWNER, None, "send email",
                "example.com", None, now=time.time())
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["mirror_sweep", "--runtime-dir", d,
                               "--max-age-secs", "0"])
            data = json.loads(out.getvalue())
            self.assertEqual(data["result"]["swept"], [])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-fresh"))

    def test_cli_mirror_sweep_nan_age_keeps_fresh_claim(self):
        # The NaN floor applies through the CLI too:
        # --max-age-secs nan must not sweep a claim
        # recorded moments ago.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            bridge_common.mirror_record_pending(
                d, "appr-fresh", OWNER, None, "send email",
                "example.com", None, now=time.time())
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["mirror_sweep", "--runtime-dir", d,
                               "--max-age-secs", "nan"])
            data = json.loads(out.getvalue())
            self.assertEqual(data["result"]["swept"], [])
            self.assertIsNotNone(
                bridge_common.mirror_get(d, "appr-fresh"))

    def test_resolve_deleted_message_records_resolution(self):
        # N4: the owner deleted the mirror message — the
        # edit fails with "message to edit not found" on
        # every cycle, so the item must resolve anyway
        # instead of staying pending forever.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def gone(chat_id, message_id, text):
                raise RuntimeError(
                    "Bad Request: message to edit not found")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0, edit_fn=gone)
            self.assertTrue(result["updated"])
            self.assertFalse(result["edited"])
            self.assertTrue(result["message_gone"])
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "allowed")

    def test_resolve_deleted_message_via_http_error_body(self):
        # Round-4 review item 1, N4 path: the same 'gone'
        # decision must fire when the failure is a real
        # HTTPError whose body (not str()) carries the
        # description — here the second phrase, 'message
        # can't be edited' (too old to edit).
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def gone(chat_id, message_id, text):
                raise _telegram_http_error(
                    "message can't be edited")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0, edit_fn=gone)
            self.assertTrue(result["updated"])
            self.assertFalse(result["edited"])
            self.assertTrue(result["message_gone"])
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "allowed")

    def test_resolve_edit_failed_error_carries_http_error_body(
            self):
        # Round-5 review item 2: the N4 edit_failed result
        # used to return bare str(exc) — 'HTTP Error 400:
        # Bad Request' — dropping the body description the
        # flagged path's reconcile_error carries. The error
        # text is built once, classified on, and returned
        # whole.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def other(chat_id, message_id, text):
                raise _telegram_http_error("chat not found")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0, edit_fn=other)
            self.assertFalse(result["updated"])
            self.assertEqual(result["reason"], "edit_failed")
            self.assertIn("chat not found", result["error"])
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "pending")

    def test_resolve_502_http_error_body_is_not_gone(self):
        # Round-5 review item 3: only a 400 carries
        # Telegram's edit descriptions. A 502 page from a
        # proxy in between can contain the 'gone' phrase by
        # accident; it must classify as transient, never as
        # a deleted message.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def proxy_error(chat_id, message_id, text):
                raise _telegram_http_error(
                    "message to edit not found",
                    code=502, msg="Bad Gateway")

            result = telegram.mirror_resolve(
                "appr-1", "allowed", time_text="10:30",
                runtime_dir=d, now=2000.0, edit_fn=proxy_error)
            self.assertFalse(result["updated"])
            self.assertEqual(result["reason"], "edit_failed")
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "pending")

    def test_classifier_ignores_non_400_http_error(self):
        # The 400 guard also holds for an exception handed
        # to the classifier directly, not only for text the
        # reconcile helper extracted (round-5 review item 3).
        err = _telegram_http_error(
            "message to edit not found",
            code=502, msg="Bad Gateway")
        self.assertFalse(
            telegram._mirror_edit_error_is_gone(err))
        err400 = _telegram_http_error(
            "message to edit not found")
        self.assertTrue(
            telegram._mirror_edit_error_is_gone(err400))

    def test_error_text_caps_long_body(self):
        # The text kept for classification and for the
        # reconcile_error / edit_failed results is capped:
        # an unbounded error page must not ride into the
        # results (round-5 review item 3).
        err = _telegram_http_error("x" * 5000)
        text = telegram._mirror_edit_error_text(err)
        self.assertLessEqual(
            len(text), telegram._MIRROR_ERROR_TEXT_LIMIT)

    def test_resolve_transient_edit_failures_resolve_after_limit(self):
        # N4: a transient edit error is retried, but after
        # MIRROR_MAX_EDIT_FAILURES attempts spanning the
        # failure window the item resolves without an edit
        # instead of staying pending forever.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            self.assertEqual(
                bridge_common.MIRROR_MAX_EDIT_FAILURES, 3)
            self.assertEqual(
                bridge_common.MIRROR_MIN_EDIT_FAILURE_WINDOW_SECS,
                3600)

            def boom(chat_id, message_id, text):
                raise RuntimeError("timeout")

            for attempt, at in ((1, 2000.0), (2, 2000.0 + 1800)):
                result = telegram.mirror_resolve(
                    "appr-1", "expired", runtime_dir=d,
                    now=at, edit_fn=boom)
                self.assertFalse(result["updated"])
                self.assertEqual(result["reason"], "edit_failed")
                self.assertEqual(result["edit_failures"], attempt)
                self.assertEqual(
                    bridge_common.mirror_get(d, "appr-1")["status"],
                    "pending")
            # The first failure's time is recorded.
            self.assertEqual(
                bridge_common.mirror_get(
                    d, "appr-1")["edit_first_failed_at"], 2000.0)
            result = telegram.mirror_resolve(
                "appr-1", "expired", runtime_dir=d, now=2000.0 + 3600,
                edit_fn=boom)
            self.assertTrue(result["updated"])
            self.assertFalse(result["edited"])
            self.assertEqual(result["edit_failures"], 3)
            self.assertEqual(
                bridge_common.mirror_get(d, "appr-1")["status"],
                "expired")

    def test_resolve_rapid_edit_failures_stay_pending(self):
        # N4: three failures inside the window are a short
        # outage, not a dead message — the item stays
        # pending instead of resolving with a stale
        # "pending" message left behind.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))

            def boom(chat_id, message_id, text):
                raise RuntimeError("timeout")

            for attempt in (1, 2, 3):
                result = telegram.mirror_resolve(
                    "appr-1", "expired", runtime_dir=d,
                    now=2000.0 + attempt, edit_fn=boom)
                self.assertFalse(result["updated"])
                self.assertEqual(result["reason"], "edit_failed")
                self.assertEqual(result["edit_failures"], attempt)
                self.assertEqual(
                    bridge_common.mirror_get(d, "appr-1")["status"],
                    "pending")
            self.assertEqual(
                bridge_common.mirror_get(
                    d, "appr-1")["edit_failures"], 3)

    def test_cli_mirror_list_and_format(self):
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            telegram.mirror_notify(
                "appr-1", kind_label="send email",
                target="example.com", runtime_dir=d, now=1000.0,
                send_fn=self._send_ok([]))
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["mirror_list", "--runtime-dir", d])
            data = json.loads(out.getvalue())
            self.assertIn("appr-1", data["result"]["items"])
            out = io.StringIO()
            with redirect_stdout(out):
                telegram.main(["approvals_format",
                               "--kind-label", "send email",
                               "--target", "example.com",
                               "--time-text", "10:00",
                               "--runtime-dir", d])
            text = json.loads(out.getvalue())["result"]["text"]
            self.assertIn("<b>مقصد:</b> example.com", text)


class TestGateHardening(unittest.TestCase):
    def _put(self, d, kind, payload, ttl=1800, now=1000.0):
        return telegram.ui_put(
            kind, payload, OWNER, runtime_dir=d, ttl_secs=ttl,
            now=now, source_key=_typed_source(d))

    def _bound_begin(self, d, entry, now=1001.0, kind="confirm"):
        telegram.ui_bind(entry["id"], 42, runtime_dir=d,
                         now=now - 0.5)
        return telegram.confirm_begin(
            entry["id"], kind=kind, chat_id=OWNER, message_id=42,
            payload_hash=entry["payload_hash"], runtime_dir=d,
            now=now, turn_class="callback")

    # N5: the approval_action kind is deferred --------------
    def test_approval_action_kind_is_deferred(self):
        # The re-review deferred the kind: no producer, no
        # consumer. The constants are gone, and an entry
        # stored under that name can no longer execute —
        # confirm_begin refuses kinds outside CONFIRM_KINDS,
        # so it is an ordinary inert kind now.
        self.assertFalse(
            hasattr(telegram, "APPROVAL_ACTION_KIND"))
        self.assertFalse(
            hasattr(telegram, "APPROVAL_ACTION_TTL_CAP"))
        self.assertFalse(
            hasattr(telegram, "APPROVAL_ACTION_DAILY_CAP"))
        self.assertEqual(telegram.CONFIRM_KINDS, ("confirm",))
        with tempfile.TemporaryDirectory() as d:
            entry = telegram.ui_put(
                "approval_action", {"action": "note", "text": "hi"},
                OWNER, runtime_dir=d, now=1000.0)
            telegram.ui_bind(entry["id"], 42, runtime_dir=d,
                             now=1000.5)
            self.assertIsNone(telegram.confirm_begin(
                entry["id"], kind="approval_action", chat_id=OWNER,
                message_id=42,
                payload_hash=entry["payload_hash"],
                runtime_dir=d, now=1001.0, turn_class="callback"))
            # It is an ordinary kind now: ui_consume accepts
            # the bound, hash-correct entry.
            self.assertIsNotNone(telegram.ui_consume(
                entry["id"], kind="approval_action", chat_id=OWNER,
                message_id=42,
                payload_hash=entry["payload_hash"],
                runtime_dir=d, now=1001.5))

    # W2 ------------------------------------------------------
    def test_audit_records_shown_begun_committed(self):
        with tempfile.TemporaryDirectory() as d:
            payload = {"command": "note", "text": "SECRET-TEXT"}
            entry = self._put(d, "confirm", payload)
            begun = self._bound_begin(d, entry)
            self.assertTrue(begun["begun"])
            self.assertTrue(telegram.action_commit(
                begun["action_id"], payload_hash=begun["payload_hash"],
                runtime_dir=d, now=1002.0, result="committed"))
            events = telegram.confirm_audit_events(d)
            sequence = [e["event"] for e in events
                        if e["entry_id"] == entry["id"]]
            self.assertEqual(sequence,
                             ["shown", "begun", "committed"])
            self.assertTrue(all(
                e["payload_hash"] == entry["payload_hash"]
                for e in events if e["entry_id"] == entry["id"]))
            # The audit stores the hash, never the payload.
            with open(os.path.join(d, "confirm-audit.jsonl"),
                      encoding="utf-8") as fh:
                self.assertNotIn("SECRET-TEXT", fh.read())

    def test_audit_records_failed_commit(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm", {"command": "note"})
            begun = self._bound_begin(d, entry)
            self.assertTrue(telegram.action_commit(
                begun["action_id"], payload_hash=begun["payload_hash"],
                runtime_dir=d, now=1002.0, result="failed"))
            events = [e["event"] for e in
                      telegram.confirm_audit_events(d)]
            self.assertIn("failed", events)

    def test_audit_records_expired_and_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm", {"command": "note"},
                              ttl=10)
            telegram.ui_bind(entry["id"], 42, runtime_dir=d,
                             now=1000.5)
            self.assertIsNone(telegram.confirm_begin(
                entry["id"], chat_id=OWNER, message_id=42,
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=2000.0, turn_class="callback"))
            entry2 = self._put(d, "confirm", {"command": "note"},
                               now=1001.0)
            telegram.ui_bind(entry2["id"], 43, runtime_dir=d,
                             now=1001.5)
            self.assertIsNone(telegram.confirm_begin(
                entry2["id"], chat_id=OWNER, message_id=43,
                payload_hash="wrong-hash", runtime_dir=d,
                now=1002.0, turn_class="callback"))
            events = {(e["entry_id"], e["event"])
                      for e in telegram.confirm_audit_events(d)}
            self.assertIn((entry["id"], "expired"), events)
            self.assertIn((entry2["id"], "rejected_invalid"),
                          events)

    # W3 ------------------------------------------------------
    def test_sensitive_command_is_stamped_by_helper(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "done", "task_id": "f-1"})
            self.assertIs(entry["data"]["sensitive"], True)
            plain = self._put(d, "confirm",
                              {"command": "note", "text": "x"},
                              now=1001.0)
            self.assertNotIn("sensitive", plain["data"])

    def test_two_step_flow(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "done", "task_id": "f-1"})
            first = self._bound_begin(d, entry)
            self.assertFalse(first["begun"])
            self.assertEqual(first["reason"],
                             "second_step_required")
            second_id = first["second_entry_id"]
            # Nothing was reserved by the first tap: a commit
            # against the first entry's action cannot succeed.
            self.assertFalse(telegram.action_commit(
                "confirm:" + entry["id"],
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=1002.0))
            # The first entry is consumed; it cannot re-arm.
            self.assertIsNone(telegram.confirm_begin(
                entry["id"], chat_id=OWNER, message_id=42,
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=1002.0, turn_class="callback"))
            # The second entry needs its own binding and the
            # NEW payload hash.
            telegram.ui_bind(second_id, 42, runtime_dir=d,
                             now=1002.5)
            self.assertIsNone(telegram.confirm_begin(
                second_id, chat_id=OWNER, message_id=42,
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=1003.0, turn_class="callback"))
            begun = telegram.confirm_begin(
                second_id, chat_id=OWNER, message_id=42,
                payload_hash=first["payload_hash"], runtime_dir=d,
                now=1004.0, turn_class="callback")
            self.assertTrue(begun["begun"])
            self.assertEqual(begun["payload"]["confirm_step"], 2)
            self.assertEqual(begun["payload"]["task_id"], "f-1")

    def test_two_step_second_entry_expires_fast(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "cancelreminder",
                               "reminder": "f-1"})
            first = self._bound_begin(d, entry)
            self.assertEqual(first["reason"],
                             "second_step_required")
            # The design fixes the second-step TTL at 120s.
            self.assertEqual(telegram.SECOND_STEP_TTL_SECS, 120)
            self.assertEqual(first["expires_at"], 1001.0 + 120)
            telegram.ui_bind(first["second_entry_id"], 42,
                             runtime_dir=d, now=1001.5)
            self.assertIsNone(telegram.confirm_begin(
                first["second_entry_id"], chat_id=OWNER,
                message_id=42,
                payload_hash=first["payload_hash"], runtime_dir=d,
                now=1001.0 + 120 + 1,
                turn_class="callback"))

    # B1: a sender-supplied confirm_step must never skip
    # the first step --------------------------------------
    def test_sender_confirm_step_is_stripped_by_ui_put(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "done", "task_id": "f-1",
                               "confirm_step": 2,
                               "step_of": "forged-parent"})
            self.assertNotIn("confirm_step", entry["data"])
            self.assertNotIn("step_of", entry["data"])
            # Sensitivity still derives from the command.
            self.assertIs(entry["data"]["sensitive"], True)

    def test_sender_confirm_step_two_cannot_skip_first_step(self):
        # Claude probe replay: ui_put {"command": "done",
        # "confirm_step": 2} used to stamp the entry
        # sensitive and let the first tap begin execution at
        # once. The first tap must still only arm step two.
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "done", "task_id": "f-1",
                               "confirm_step": 2})
            first = self._bound_begin(d, entry)
            self.assertFalse(first["begun"])
            self.assertEqual(first["reason"],
                             "second_step_required")
            second_id = first["second_entry_id"]
            telegram.ui_bind(second_id, 42, runtime_dir=d,
                             now=1002.5)
            begun = telegram.confirm_begin(
                second_id, chat_id=OWNER, message_id=42,
                payload_hash=first["payload_hash"], runtime_dir=d,
                now=1004.0, turn_class="callback")
            self.assertTrue(begun["begun"])

    def test_confirm_rejects_non_dict_payload(self):
        # B2: a confirm payload that is not an object carries
        # no "command", so no sensitivity could be derived
        # from it — the Claude probes (a JSON list payload)
        # executed single-step. ui_put refuses it now.
        with tempfile.TemporaryDirectory() as d:
            for bad in (["done"], "done", 42):
                with self.assertRaises(ValueError):
                    self._put(d, "confirm", bad)
            # The refusal is scoped to confirm kinds: other
            # kinds still store arbitrary JSON.
            entry = telegram.ui_put(
                "menu", ["page", 2], OWNER, runtime_dir=d,
                now=1000.0)
            self.assertEqual(entry["data"], ["page", 2])

    def test_confirm_begin_rejects_legacy_non_dict_payload(self):
        # B2: a non-dict confirm entry stored before the
        # ui_put refusal (pre-fix state) must never execute
        # single-step by default.
        with tempfile.TemporaryDirectory() as d:
            _owner_runtime(d)
            payload = ["done"]
            entry = {
                "id": "legacy-non-dict",
                "kind": "confirm",
                "chat_id": OWNER,
                "message_id": 42,
                "bound": True,
                "created_at": 1000.0,
                "expires_at": 2000.0,
                "consumed": False,
                "source_turn_class": "typed",
                "payload_hash": telegram._payload_hash(payload),
                "data": payload,
            }
            bridge_common.atomic_write_json(
                os.path.join(d, "ui-state.json"),
                {"entries": {entry["id"]: entry},
                 "daily_counts": {}})
            self.assertIsNone(telegram.confirm_begin(
                entry["id"], chat_id=OWNER, message_id=42,
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=1001.0, turn_class="callback"))
            events = [e for e in telegram.confirm_audit_events(d)
                      if e["entry_id"] == entry["id"]]
            self.assertEqual([e["event"] for e in events],
                             ["rejected_invalid"])

    # B2-residual: spelling variants of a sensitive command
    # must be two-step or refused -------------------------
    def test_sensitive_spelling_variants_are_two_step(self):
        # Claude probe replay: every spelling in this table
        # executed single-step on the first tap. Each one
        # must now be two-step.
        variants = (
            "done", "/done", "Done", "DONE", " done ",
            "//done", "/ /done", "done f-1",
            "/done extra args", "done@mybot", "/done@mybot",
            "/done@Shwihsjsbot", "done:", "done/",
            "\uff24\uff2f\uff2e\uff25",
            "\uff44\uff4f\uff4e\uff45",
            "do\u200bne", "do\u200cne", "d-o-n-e",
            "cancelreminder", "/cancelreminder",
            "CancelReminder", "cancel_reminder",
            "cancel-reminder", "Cancel-Reminder",
            "cancelreminder f-1",
            "\uff23\uff21\uff2e\uff23\uff25"
            "\uff2c\uff32\uff25\uff2d\uff29"
            "\uff2e\uff24\uff25\uff32",
        )
        for variant in variants:
            with self.subTest(variant=variant), \
                    tempfile.TemporaryDirectory() as d:
                entry = self._put(
                    d, "confirm",
                    {"command": variant, "task_id": "f-1"})
                self.assertIs(entry["data"]["sensitive"], True,
                              variant)
                first = self._bound_begin(d, entry)
                self.assertFalse(first["begun"], variant)
                self.assertEqual(first["reason"],
                                 "second_step_required", variant)

    def test_unknown_confirm_command_is_refused(self):
        # B2-residual: the allow-list is fail-closed. A
        # confirm naming anything outside (note, progress,
        # done, cancelreminder) — an unknown action, a
        # substring such as "donenow", a non-string — is
        # refused outright, never stored for a first tap.
        # "cancel reminder" belongs here too: its first
        # token is "cancel", which is no command.
        for bad in ("donenow", "done-now", "wipe", "delete",
                    "cancel", "cancel reminder", "done!",
                    "done:3", "", 42, ["done"],
                    {"command": "done"}):
            with self.subTest(command=repr(bad)), \
                    tempfile.TemporaryDirectory() as d:
                with self.assertRaises(ValueError):
                    self._put(d, "confirm",
                              {"command": bad, "task_id": "f-1"})

    def test_confirm_without_command_is_sensitive_by_default(self):
        # B2-residual: a payload with no "command" field
        # used to execute single-step on the first tap
        # simply by omitting the field. It is sensitive by
        # default now (two-step).
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"action": "note", "text": "x"})
            self.assertIs(entry["data"]["sensitive"], True)
            first = self._bound_begin(d, entry)
            self.assertFalse(first["begun"])
            self.assertEqual(first["reason"],
                             "second_step_required")
            # An explicit command: None is the same as
            # absent — still two-step, not a refusal.
            entry2 = self._put(d, "confirm",
                               {"command": None, "text": "x"},
                               now=1002.0)
            self.assertIs(entry2["data"]["sensitive"], True)

    def test_known_non_sensitive_spellings_stay_single_step(self):
        # The allow-list admits the ordinary confirm
        # commands in any spelling, and they stay
        # single-step.
        for variant in ("note", "/note", "Note", "NOTE",
                        "note@bot", "note extra", "remind",
                        "Remind", "progress", "/progress"):
            with self.subTest(variant=variant), \
                    tempfile.TemporaryDirectory() as d:
                entry = self._put(
                    d, "confirm",
                    {"command": variant, "text": "x"})
                self.assertNotIn("sensitive", entry["data"],
                                 variant)
                begun = self._bound_begin(d, entry)
                self.assertTrue(begun["begun"], variant)

    def test_menu_and_locales_carry_approvals(self):
        self.assertIn("approvals", telegram.BOT_COMMAND_NAMES)
        en = {c["command"]: c["description"]
              for c in telegram.bot_commands("en")}
        self.assertEqual(en["approvals"],
                         "Approvals waiting in the app")
        fa = bridge_common.load_locale("fa")
        en_strings = bridge_common.load_locale("en")
        fa_keys = {k for k in fa if k.startswith("approvals_")}
        en_keys = {k for k in en_strings
                   if k.startswith("approvals_")}
        self.assertEqual(fa_keys, en_keys)
        self.assertIn("cmd_approvals_desc", fa)
        self.assertIn("cmd_approvals_desc", en_strings)


    def test_explicit_sensitive_flag_two_steps(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"action": "wipe", "sensitive": True})
            first = self._bound_begin(d, entry)
            self.assertEqual(first["reason"],
                             "second_step_required")

    def test_non_sensitive_stays_single_step(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "note", "text": "x"})
            begun = self._bound_begin(d, entry)
            self.assertTrue(begun["begun"])

    # N7: the returned payload is the stored payload --
    def test_begun_payload_is_stored_payload_with_stamps(self):
        # The payload confirm_begin returns is the stored
        # payload, including the helper-stamped keys
        # (sensitive, source_turn_class, confirm_step on step
        # two). A sender comparing it for equality against
        # the payload it originally sent would see a
        # mismatch — compare by hash, never by equality.
        with tempfile.TemporaryDirectory() as d:
            sent = {"command": "done", "task_id": "f-1"}
            entry = self._put(d, "confirm", dict(sent))
            first = self._bound_begin(d, entry)
            second_id = first["second_entry_id"]
            telegram.ui_bind(second_id, 42, runtime_dir=d,
                             now=1002.5)
            begun = telegram.confirm_begin(
                second_id, chat_id=OWNER, message_id=42,
                payload_hash=first["payload_hash"], runtime_dir=d,
                now=1004.0, turn_class="callback")
            self.assertTrue(begun["begun"])
            expected = dict(entry["data"])
            expected["confirm_step"] = 2
            self.assertEqual(begun["payload"], expected)
            self.assertNotEqual(begun["payload"], sent)
            self.assertIs(begun["payload"]["sensitive"], True)
            self.assertEqual(begun["payload"]["confirm_step"], 2)
            self.assertEqual(
                begun["payload_hash"],
                telegram._payload_hash(begun["payload"]))

    # N6: the audit log must reconstruct a dispute ----
    def test_audit_carries_step_of_and_command(self):
        # Step two is linked to step one in the log
        # (step_of), the command is named, and the first tap
        # has its own event — enough to reconstruct a
        # dispute from the audit log alone.
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "done", "task_id": "f-1"})
            first = self._bound_begin(d, entry)
            second_id = first["second_entry_id"]
            telegram.ui_bind(second_id, 42, runtime_dir=d,
                             now=1002.5)
            begun = telegram.confirm_begin(
                second_id, chat_id=OWNER, message_id=42,
                payload_hash=first["payload_hash"], runtime_dir=d,
                now=1004.0, turn_class="callback")
            self.assertTrue(begun["begun"])
            self.assertTrue(telegram.action_commit(
                begun["action_id"],
                payload_hash=begun["payload_hash"],
                runtime_dir=d, now=1005.0, result="committed"))
            events = telegram.confirm_audit_events(d)
            by_id = {}
            for event in events:
                by_id.setdefault(event["entry_id"], []).append(event)
            first_events = by_id[entry["id"]]
            self.assertEqual(
                [e["event"] for e in first_events],
                ["shown", "first_tap"])
            self.assertTrue(all(
                e.get("command") == "done" for e in first_events))
            self.assertTrue(all(
                "step_of" not in e for e in first_events))
            second_events = by_id[second_id]
            self.assertEqual(
                [e["event"] for e in second_events],
                ["shown", "begun", "committed"])
            self.assertTrue(all(
                e.get("step_of") == entry["id"]
                for e in second_events))
            self.assertTrue(all(
                e.get("command") == "done" for e in second_events))

    def test_audit_invalid_uses_stored_kind(self):
        # An expired/invalid tap is logged with the stored
        # entry's kind, not the kind the caller passed to
        # confirm_begin.
        with tempfile.TemporaryDirectory() as d:
            quiz = telegram.ui_put(
                "quiz", {"command": "note", "text": "x"}, OWNER,
                runtime_dir=d, now=1000.0)
            telegram.ui_bind(quiz["id"], 42, runtime_dir=d,
                             now=1000.5)
            self.assertIsNone(telegram.confirm_begin(
                quiz["id"], kind="confirm", chat_id=OWNER,
                message_id=42,
                payload_hash=quiz["payload_hash"], runtime_dir=d,
                now=1001.0, turn_class="callback"))
            events = [e for e in telegram.confirm_audit_events(d)
                      if e["entry_id"] == quiz["id"]]
            rejected = [e for e in events
                        if e["event"] == "rejected_invalid"]
            self.assertEqual(len(rejected), 1)
            self.assertEqual(rejected[0]["kind"], "quiz")
            self.assertEqual(rejected[0]["command"], "note")
            # And an expired confirm entry logs its stored
            # kind and command too.
            entry = self._put(d, "confirm",
                              {"command": "note", "text": "x"},
                              ttl=10, now=1001.0)
            telegram.ui_bind(entry["id"], 43, runtime_dir=d,
                             now=1001.5)
            self.assertIsNone(telegram.confirm_begin(
                entry["id"], chat_id=OWNER, message_id=43,
                payload_hash=entry["payload_hash"], runtime_dir=d,
                now=2000.0, turn_class="callback"))
            expired = [e for e in telegram.confirm_audit_events(d)
                       if e["entry_id"] == entry["id"]
                       and e["event"] == "expired"]
            self.assertEqual(len(expired), 1)
            self.assertEqual(expired[0]["kind"], "confirm")
            self.assertEqual(expired[0]["command"], "note")

    def test_audit_write_failure_reports_to_stderr(self):
        # A swallowed OSError used to lose the audit record
        # invisibly; it is reported on stderr now.
        with tempfile.TemporaryDirectory() as d:
            err = io.StringIO()
            with mock.patch.object(os, "makedirs",
                                   side_effect=OSError("disk full")):
                with redirect_stderr(err):
                    telegram._confirm_audit(
                        d, "shown", entry_id="x", kind="confirm")
            self.assertIn("confirm audit write failed",
                          err.getvalue())
            self.assertIn("disk full", err.getvalue())

    # W5 ------------------------------------------------------
    def test_simultaneous_confirm_begin_executes_once(self):
        with tempfile.TemporaryDirectory() as d:
            entry = self._put(d, "confirm",
                              {"command": "note", "text": "x"})
            telegram.ui_bind(entry["id"], 42, runtime_dir=d,
                             now=1000.5)
            barrier = threading.Barrier(2)
            results = []

            def begin():
                barrier.wait(timeout=10)
                results.append(telegram.confirm_begin(
                    entry["id"], chat_id=OWNER, message_id=42,
                    payload_hash=entry["payload_hash"],
                    runtime_dir=d, now=1001.0,
                    turn_class="callback"))

            threads = [threading.Thread(target=begin)
                       for _ in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=30)
            begun = [r for r in results
                     if isinstance(r, dict) and r.get("begun")]
            self.assertEqual(len(begun), 1)
            begun_events = [e for e in
                            telegram.confirm_audit_events(d)
                            if e["event"] == "begun"]
            self.assertEqual(len(begun_events), 1)


if __name__ == "__main__":
    unittest.main()
