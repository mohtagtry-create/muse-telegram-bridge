"""Tests for the fast lane: poller/fast_lane.py (the
pre-wake lane), the /fast control command, and the settings
plumbing behind them.

The provider HTTP call is fully mocked (a fake opener plus a
fake credential surrogate): no test touches the real network.
Sends go through a fake telegram.send_text that records its
calls.
"""
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "poller"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "bin"))
import bridge_common  # noqa: E402
import fast_lane  # noqa: E402
import poller  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402

OWNER = 111111111


def _update(uid, mid, text=None, date=None, **msg_extra):
    msg = {"message_id": mid,
           "date": int(time.time()) if date is None else date,
           "from": {"id": OWNER},
           "chat": {"id": OWNER, "type": "private"}}
    if text is not None:
        msg["text"] = text
    msg.update(msg_extra)
    return {"update_id": uid, "message": msg}


def _payload(update, allow_groups=False):
    kind, payload = bridge_common.classify(
        update, OWNER, allow_groups=allow_groups)
    assert kind is not None, "test fixture update did not classify"
    return payload


def _groq_payload(content):
    return {"choices": [{"message": {"content": content}}]}


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """Scripted provider transport. Each script entry is one
    of ("content", text), ("http", code), ("raise",
    exception)."""

    def __init__(self, script):
        self.script = list(script)
        self.requests = []

    def open(self, request, timeout=None):
        self.requests.append(request)
        if not self.script:
            raise AssertionError(
                "Provider called more often than scripted")
        action = self.script.pop(0)
        if action[0] == "content":
            return _FakeResponse(_groq_payload(action[1]))
        if action[0] == "http":
            raise urllib.error.HTTPError(
                request.full_url, action[1], "error", None, None)
        raise action[1]

    def bodies(self):
        return [json.loads(r.data.decode("utf-8"))
                for r in self.requests]


def _fake_surrogate(request, credential_name, *, entry_name="access_token",
                    allowed_hosts):
    assert credential_name == "custom.groq"
    assert list(allowed_hosts) == ["api.groq.com"]
    request.add_header("Authorization", "Bearer test-surrogate")


class FastLaneCase(unittest.TestCase):
    """Temp runtime + inbox + handled, fast lane enabled, the
    provider call and Telegram sends mocked."""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.inbox = os.path.join(self.dir, "inbox.jsonl")
        self.handled = os.path.join(self.dir, "handled.txt")
        self._write_settings({"fast_lane": True})
        self.sends = []
        self.rich_calls = []
        self.plain_sends = []
        self.edits = []
        self.rich_error = None
        self.rich_result = None
        self.opener = None
        self._patches = [
            # Hermetic (round-7 B5): the suite must not depend
            # on the host having the Muse credential helpers —
            # without this patch, provider_chat bails before the
            # mocked transport on any machine without /opt/muse
            # and these tests fail there (CI included).
            mock.patch.object(fast_lane, "HAVE_MUSE_CREDENTIALS",
                              True),
            mock.patch.object(fast_lane, "add_surrogate_to_request",
                              self._surrogate()),
            mock.patch.object(telegram, "send_text", self._fake_send),
            mock.patch.object(telegram, "send_rich",
                              self._fake_send_rich),
            mock.patch.object(telegram, "edit_rich",
                              self._fake_edit_rich),
        ]
        for patch in self._patches:
            patch.start()

    def _surrogate(self):
        return _fake_surrogate

    def tearDown(self):
        for patch in self._patches:
            patch.stop()
        self._tmp.cleanup()

    def _write_settings(self, data):
        with open(os.path.join(self.dir, "settings.json"), "w",
                  encoding="utf-8") as f:
            json.dump(data, f)

    def _fake_send(self, chat_id, text, reply_to=None, parse_mode=None,
                   **kwargs):
        self.sends.append({"chat_id": chat_id, "text": text,
                           "reply_to": reply_to,
                           "parse_mode": parse_mode})
        self.plain_sends.append({"chat_id": chat_id, "text": text,
                                 "reply_to": reply_to,
                                 "parse_mode": parse_mode})
        return [{"ok": True, "result": {"message_id": 900}}]

    def _fake_send_rich(self, chat_id, text, reply_to=None,
                        rtl=False, draft_id=None, **kwargs):
        self.rich_calls.append({"chat_id": chat_id, "text": text,
                                "reply_to": reply_to, "rtl": rtl,
                                "draft_id": draft_id})
        if self.rich_error is not None:
            raise self.rich_error
        if self.rich_result is not None:
            return self.rich_result
        self.sends.append({"chat_id": chat_id, "text": text,
                           "reply_to": reply_to, "rich": True,
                           "draft_id": draft_id})
        return {"ok": True, "result": {"message_id": 900}}

    def _fake_edit_rich(self, chat_id, message_id, text, rtl=False,
                        **kwargs):
        self.edits.append({"chat_id": chat_id,
                           "message_id": message_id, "text": text,
                           "rtl": rtl})
        self.sends.append({"chat_id": chat_id, "text": text,
                           "reply_to": None,
                           "edit_id": message_id})
        return {"ok": True, "result": {"message_id": message_id}}

    def _script_groq(self, script):
        self.opener = _FakeOpener(script)
        patch = mock.patch.object(
            urllib.request, "build_opener",
            lambda *a, **k: self.opener)
        patch.start()
        self._patches.append(patch)

    def _append_inbox(self, update):
        with open(self.inbox, "a", encoding="utf-8") as f:
            f.write(json.dumps(update, ensure_ascii=False) + "\n")

    def _attempt(self, payload, **kwargs):
        return fast_lane.attempt(
            self.dir, self.inbox, self.handled, OWNER, payload,
            **kwargs)

    def _handled_keys(self):
        try:
            with open(self.handled, encoding="utf-8") as f:
                return {line.strip() for line in f if line.strip()}
        except OSError:
            return set()

    def _inbox_entries(self):
        entries = []
        try:
            with open(self.inbox, encoding="utf-8") as f:
                for line in f:
                    if line.strip():
                        entries.append(json.loads(line))
        except OSError:
            pass
        return entries

    def _records(self):
        return [e for e in self._inbox_entries()
                if e.get("groq_lane") is True]


class TestSettings(unittest.TestCase):
    def test_defaults_when_nothing_stored(self):
        with tempfile.TemporaryDirectory() as d:
            settings = fast_lane.load_settings(d)
            self.assertFalse(settings["enabled"])
            self.assertEqual(settings["model_small"],
                             "openai/gpt-oss-20b")
            self.assertEqual(settings["model_big"],
                             "openai/gpt-oss-120b")

    def test_models_come_from_settings_not_hardcode(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"fast_lane": True,
                           "fast_lane_model_small": "custom/small-1",
                           "fast_lane_model_big": "custom/big-9"}, f)
            settings = fast_lane.load_settings(d)
            self.assertTrue(settings["enabled"])
            self.assertEqual(settings["model_small"], "custom/small-1")
            self.assertEqual(settings["model_big"], "custom/big-9")

    def test_provider_defaults_are_groq(self):
        with tempfile.TemporaryDirectory() as d:
            settings = fast_lane.load_settings(d)
            self.assertEqual(settings["api_base"],
                             "https://api.groq.com/openai/v1")
            self.assertEqual(settings["connection"], "custom.groq")

    def test_provider_comes_from_settings(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"fast_lane_api_base":
                           "https://llm.example.net/v1",
                           "fast_lane_connection": "custom.other"}, f)
            settings = fast_lane.load_settings(d)
            self.assertEqual(settings["api_base"],
                             "https://llm.example.net/v1")
            self.assertEqual(settings["connection"], "custom.other")

    def test_implausible_api_base_is_unusable(self):
        # A stored base that is not even a plausible string is
        # dropped to None at load time; a plausible string with
        # a malformed shape is rejected by the endpoint builder
        # (TestProviderEndpoint). Either way the lane's calls
        # error out and the message takes the normal path —
        # never a silent call to the default provider instead.
        for junk in ("", "   ", "has space", 123, ["https://x"]):
            with tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "settings.json"), "w") as f:
                    json.dump({"fast_lane_api_base": junk}, f)
                self.assertIsNone(
                    fast_lane.load_settings(d)["api_base"],
                    repr(junk))

    def test_implausible_connection_is_unusable(self):
        for junk in ("", "   ", "has space", 42, ["custom.groq"]):
            with tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "settings.json"), "w") as f:
                    json.dump({"fast_lane_connection": junk}, f)
                self.assertIsNone(
                    fast_lane.load_settings(d)["connection"],
                    repr(junk))

    def test_config_is_fallback_and_settings_win(self):
        with tempfile.TemporaryDirectory() as d:
            config = os.path.join(d, "config.json")
            with open(config, "w") as f:
                json.dump({"fast_lane": True,
                           "fast_lane_model_small": "cfg/small"}, f)
            settings = fast_lane.load_settings(d)
            self.assertTrue(settings["enabled"])
            self.assertEqual(settings["model_small"], "cfg/small")
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"fast_lane_model_small": "live/small"}, f)
            settings = fast_lane.load_settings(d)
            self.assertEqual(settings["model_small"], "live/small")
            # The flag is not a bool in settings.json, so the
            # config value still rules it.
            self.assertTrue(settings["enabled"])

    def test_invalid_persona_falls_back_to_neutral(self):
        for bad in ("", "   ", 42, "x" * 5000):
            with tempfile.TemporaryDirectory() as d:
                with open(os.path.join(d, "settings.json"), "w") as f:
                    json.dump({"fast_lane_persona": bad}, f)
                self.assertEqual(
                    fast_lane.load_settings(d)["persona"],
                    fast_lane.DEFAULT_PERSONA)

    def test_default_persona_is_neutral(self):
        # Round-7 B3 / round-8 R8-1: the shipped persona must
        # carry no real name and no personal detail — the repo
        # is public. The owner's own persona arrives via
        # runtime settings at deploy time, never via the repo.
        # This is a property check, not a content probe: the
        # persona text is pinned by digest, so ANY edit to it
        # (re-adding a name included) goes red until a human
        # re-pins the digest — and no form of the real strings,
        # whole or in fragments, exists in this file for the
        # check to compare against. (An earlier draft probed
        # for the strings built from fragments; that was
        # obfuscation, not removal, and round 8 sent it back.)
        import hashlib
        digest = hashlib.sha256(
            fast_lane.DEFAULT_PERSONA.encode("utf-8")).hexdigest()
        self.assertEqual(
            digest,
            "3aa2bf07454d435dfd3ca774fc16ba272d36d72c42a9af0cdc3925"
            "97bbdc86d0")
        # The prompts the models actually receive are the
        # pinned persona plus the fixed triage suffixes.
        self.assertTrue(fast_lane.SMALL_SYSTEM_PROMPT.startswith(
            fast_lane.DEFAULT_PERSONA))
        self.assertTrue(fast_lane.BIG_SYSTEM_PROMPT.startswith(
            fast_lane.DEFAULT_PERSONA))
        with tempfile.TemporaryDirectory() as d:
            settings = fast_lane.load_settings(d)
            self.assertEqual(settings["persona"],
                             fast_lane.DEFAULT_PERSONA)

    def test_persona_comes_from_settings(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"fast_lane_persona": "پرسونای سفارشی"}, f)
            self.assertEqual(fast_lane.load_settings(d)["persona"],
                             "پرسونای سفارشی")

    def test_invalid_model_values_fall_back(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "settings.json"), "w") as f:
                json.dump({"fast_lane": "yes",
                           "fast_lane_model_small": "has space",
                           "fast_lane_model_big": 42}, f)
            settings = fast_lane.load_settings(d)
            self.assertFalse(settings["enabled"])
            self.assertEqual(settings["model_small"],
                             fast_lane.DEFAULT_MODEL_SMALL)
            self.assertEqual(settings["model_big"],
                             fast_lane.DEFAULT_MODEL_BIG)


class TestEligibility(FastLaneCase):
    def test_plain_typed_text_is_eligible(self):
        payload = _payload(_update(1, 10, "سلام، خوبی؟"))
        self.assertTrue(fast_lane.eligible(payload, self.dir))

    def test_command_never_enters(self):
        payload = _payload(_update(1, 10, "/note سلام"))
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_parsed_command_field_alone_bars_entry(self):
        # A payload carrying a parsed command is a command turn
        # even when its text does not start with "/" (the gate
        # stamps the field, and the lane trusts the field, not
        # the spelling).
        payload = {"kind": "message", "origin": "typed_text",
                   "turn_class": "typed", "command_class": "message",
                   "parsed_command": "fast", "chat_type": "private",
                   "chat_id": OWNER, "message_id": 10,
                   "text": "fast"}
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_photo_and_voice_never_enter(self):
        photo = _payload(_update(1, 10, photo=[{"file_id": "x"}]))
        self.assertFalse(fast_lane.eligible(photo, self.dir))
        voice = _payload(_update(2, 11, voice={"file_id": "y",
                                               "duration": 3}))
        self.assertFalse(fast_lane.eligible(voice, self.dir))

    def test_album_item_never_enters(self):
        payload = _payload(_update(1, 10, "کپشن",
                                   media_group_id="mg1"))
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_forwarded_text_never_enters(self):
        payload = _payload(_update(1, 10, "متن فورواردی",
                                   forward_date=1700000000))
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_reply_to_message_never_enters(self):
        # A reply's meaning lives in the message it answers; as
        # a standalone text it can look simple while it is not,
        # so a reply never enters the lane (round-7 follow-up).
        update = _update(
            1, 10, "بله، انجامش بده",
            reply_to_message={
                "message_id": 42, "date": 1700000000,
                "from": {"id": OWNER},
                "chat": {"id": OWNER, "type": "private"},
                "text": "فایل را پاک کنم؟"})
        payload = _payload(update)
        self.assertEqual(payload.get("reply_to_message_id"), 42)
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_stopped_key_never_enters(self):
        payload = _payload(_update(1, 10, "سلام"))
        bridge_common.write_stop_marker(
            self.dir, "one", OWNER, 10, [f"{OWNER}:10"])
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_group_chat_never_enters(self):
        update = _update(1, 10, "سلام")
        update["message"]["chat"] = {"id": -100, "type": "group"}
        update["message"]["from"] = {"id": OWNER}
        payload = _payload(update, allow_groups=True)
        self.assertFalse(fast_lane.eligible(payload, self.dir))


class TestAttemptDecisions(FastLaneCase):
    def test_small_answers_directly(self):
        self._script_groq([("content", "سلام! خوبم، تو چطوری؟")])
        update = _update(1, 10, "سلام، خوبی؟")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertTrue(self._attempt(payload))
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.sends[0]["text"], "سلام! خوبم، تو چطوری؟")
        # The answer goes out through the rich path (the
        # unification batch): it finalizes the message's
        # thinking draft and threads to the source message,
        # and the plain HTML send is not touched.
        self.assertTrue(self.sends[0]["rich"])
        self.assertEqual(self.sends[0]["draft_id"], 10)
        self.assertEqual(self.sends[0]["reply_to"], 10)
        self.assertEqual(self.plain_sends, [])
        self.assertNotIn("[[", self.sends[0]["text"])
        self.assertIn(f"{OWNER}:10", self._handled_keys())
        records = self._records()
        self.assertEqual(len(records), 1)
        record = records[0]["groq_lane_record"]
        self.assertEqual(record["question"], "سلام، خوبی؟")
        self.assertEqual(record["answer"], "سلام! خوبم، تو چطوری؟")
        self.assertEqual(record["model"], "openai/gpt-oss-20b")
        bodies = self.opener.bodies()
        self.assertEqual(bodies[0]["model"], "openai/gpt-oss-20b")

    def test_record_is_flagged_groq_lane_not_fast_lane(self):
        # The inbox flag is groq_lane: the scan's own slim-wake
        # stamp already owns the name fast_lane, and the two
        # must never be confused (round-7 follow-up).
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        records = self._records()
        self.assertEqual(len(records), 1)
        self.assertIs(records[0].get("groq_lane"), True)
        self.assertNotIn("fast_lane", records[0])
        self.assertIn("groq_lane_record", records[0])

    def test_request_uses_the_configured_persona(self):
        self._write_settings(
            {"fast_lane": True,
             "fast_lane_persona": "پرسونای سفارشی تست"})
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        system = self.opener.bodies()[0]["messages"][0]
        self.assertEqual(system["role"], "system")
        self.assertTrue(
            system["content"].startswith("پرسونای سفارشی تست"))

    def test_small_use_big_calls_big_model(self):
        self._script_groq([("content", "[[USE_BIG]]"),
                           ("content", "جواب کامل و دقیق")])
        update = _update(1, 10, "چرا آسمان آبی است؟ کامل توضیح بده")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertTrue(self._attempt(payload))
        bodies = self.opener.bodies()
        self.assertEqual([b["model"] for b in bodies],
                         ["openai/gpt-oss-20b", "openai/gpt-oss-120b"])
        self.assertEqual(len(self.sends), 1)
        self.assertEqual(self.sends[0]["text"], "جواب کامل و دقیق")
        self.assertNotIn("[[USE_BIG]]", self.sends[0]["text"])
        self.assertEqual(self._records()[0]["groq_lane_record"]["model"],
                         "openai/gpt-oss-120b")

    def test_small_escalate_falls_back_silently(self):
        self._script_groq([("content", "[[ESCALATE]]")])
        update = _update(1, 10, "فایل جزوه‌ام را بفرست")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())
        self.assertEqual(self._records(), [])

    def test_big_escalate_falls_back_silently(self):
        self._script_groq([("content", "[[USE_BIG]]"),
                           ("content", "[[ESCALATE]]")])
        update = _update(1, 10, "برنامه‌ی مطالعه‌ام را چک کن")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())
        self.assertEqual(self._records(), [])

    def test_tokens_are_never_sent_to_owner(self):
        # Even a token with trailing text is a decision, not an
        # answer: the text after it is discarded, never sent.
        self._script_groq([("content", "[[ESCALATE]] چون ابزار می‌خواهد")])
        update = _update(1, 10, "یادآوری کن")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])

    def test_big_use_big_falls_back_never_sends_none(self):
        # Round-7 B1: the big model answering [[USE_BIG]] is
        # not an answer. The lane must fall back to the wake —
        # never send the text "None" and never mark the turn
        # handled (the message would be lost for good).
        self._script_groq([("content", "[[USE_BIG]]"),
                           ("content", "[[USE_BIG]]")])
        update = _update(1, 10, "سؤال خیلی سخت")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())
        self.assertEqual(self._records(), [])
        self.assertEqual(len(self.opener.requests), 2)

    def _assert_small_reply_escalates(self, reply):
        self._script_groq([("content", reply)])
        update = _update(1, 10, "یادآوری کن")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())
        self.assertEqual(self._records(), [])

    def test_token_after_a_preamble_escalates(self):
        # Round-7 B2: a token anywhere in the reply is a
        # decision — a preamble must not smuggle it to the
        # owner as answer text while the agent never wakes.
        self._assert_small_reply_escalates("حتماً.\n[[ESCALATE]]")

    def test_token_in_backticks_escalates(self):
        self._assert_small_reply_escalates("`[[ESCALATE]]`")

    def test_token_in_bold_escalates(self):
        self._assert_small_reply_escalates("**[[ESCALATE]]**")

    def test_token_in_html_tag_escalates(self):
        self._assert_small_reply_escalates("<b>[[ESCALATE]]</b>")

    def test_lowercase_token_escalates(self):
        self._assert_small_reply_escalates("[[escalate]]")

    def test_partial_single_bracket_token_escalates(self):
        # A mangled token is still a token the model meant as
        # a decision: when in doubt, send it up.
        self._assert_small_reply_escalates("[ESCALATE]")

    def test_partial_use_big_token_escalates(self):
        # The partial-token branch's distinct behaviour: a
        # mangled single-bracket token escalates outright,
        # even when it names the big model. The normalising
        # fallback alone would route this to the big model
        # (its letters are exactly "usebig"), so this test is
        # what still pins the partial branch.
        self._script_groq([("content", "[USE_BIG]")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.sends, [])
        self.assertEqual(len(self.opener.requests), 1)

    def test_escalate_wins_when_both_tokens_appear(self):
        self._script_groq(
            [("content", "[[USE_BIG]] — نه، صبر کن: [[ESCALATE]]")])
        update = _update(1, 10, "یادآوری کن")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.sends, [])
        # Escalate won outright: the big model was never called.
        self.assertEqual(len(self.opener.requests), 1)

    def test_use_big_token_mid_reply_routes_to_big(self):
        self._script_groq([("content", "این سخت است: [[USE_BIG]]"),
                           ("content", "جواب کامل")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.opener.requests), 2)
        self.assertEqual(self.sends[0]["text"], "جواب کامل")

    def _assert_small_reply_uses_big(self, reply):
        self._script_groq([("content", reply),
                           ("content", "جواب کامل")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.opener.requests), 2)
        self.assertEqual(self.sends[0]["text"], "جواب کامل")

    # Round-8 R8-2: round 7 taught the parser the well-formed
    # token shapes, but models mangle tokens in more ways —
    # unclosed, bracketless, re-separated, decorated, escaped.
    # Every mangled shape below was delivered to the owner as
    # answer text (and the turn marked handled) before the
    # normalising fallback existed. Detection now reduces the
    # reply to bare letters (HTML entities unescaped, NFKC,
    # case-folded, everything non-alphabetic dropped) and
    # matches on that: "escalate" anywhere escalates, and a
    # reply that is nothing but "usebig" routes to the big
    # model. Over-triggering is the safe direction: the
    # message falls back to the agent, never to a junk send.

    def test_unclosed_token_escalates(self):
        self._assert_small_reply_escalates("[[ESCALATE")

    def test_bare_escalate_word_escalates(self):
        self._assert_small_reply_escalates("ESCALATE")

    def test_token_wrapped_in_bold_markers_escalates(self):
        self._assert_small_reply_escalates("[[**ESCALATE**]]")

    def test_token_wrapped_in_backticks_escalates(self):
        self._assert_small_reply_escalates("[[`ESCALATE`]]")

    def test_token_with_trailing_period_escalates(self):
        self._assert_small_reply_escalates("[[ESCALATE.]]")

    def test_token_with_reason_suffix_escalates(self):
        self._assert_small_reply_escalates(
            "[[ESCALATE: needs memory]]")

    def test_fullwidth_token_escalates(self):
        self._assert_small_reply_escalates("［［ESCALATE］］")

    def test_zero_width_inside_token_escalates(self):
        self._assert_small_reply_escalates("[[ESC\u200bALATE]]")

    def test_html_escaped_token_escalates(self):
        self._assert_small_reply_escalates(
            "&#91;&#91;ESCALATE&#93;&#93;")

    def test_bare_use_big_word_uses_big(self):
        self._assert_small_reply_uses_big("USE_BIG")

    def test_use_big_with_space_uses_big(self):
        self._assert_small_reply_uses_big("[[USE BIG]]")

    def test_use_big_with_hyphen_uses_big(self):
        self._assert_small_reply_uses_big("[[USE-BIG]]")

    def test_use_big_without_separator_uses_big(self):
        self._assert_small_reply_uses_big("[[USEBIG]]")

    # Round-9 nits (Claude approved round 9 but flagged two
    # tails to fix before the lane is switched on):
    # (1) a USE_BIG that drags a short reason behind it is
    # still the model asking for the big model, but the
    # reduced-letters fallback only accepted the reply that
    # was exactly "usebig", so these shapes leaked to the
    # owner as answer text; (2) a homoglyph inside the
    # token — a Cyrillic or Greek lookalike letter — survives
    # NFKC (it folds width, not script), so the reduced
    # letters never spelled "escalate".

    def test_use_big_with_reason_suffix_uses_big(self):
        self._assert_small_reply_uses_big("[[USE BIG: complex]]")

    def test_use_big_word_then_reason_uses_big(self):
        self._assert_small_reply_uses_big("USE BIG\nbecause hard")

    def test_use_big_model_suffix_uses_big(self):
        self._assert_small_reply_uses_big("[[USE_BIG_MODEL]]")

    def test_cyrillic_lookalike_token_escalates(self):
        # The А below is Cyrillic (U+0410), not Latin.
        self._assert_small_reply_escalates("[[ESC\u0410LATE]]")

    def test_greek_lookalike_token_escalates(self):
        # The Α below is Greek (U+0391), not Latin.
        self._assert_small_reply_escalates("[[ESC\u0391LATE]]")

    def test_answer_using_use_and_big_as_words_stays_an_answer(self):
        # The normalising fallback must not over-trigger on an
        # ordinary answer: "use" and "big" as separate English
        # words are not a token — only a reply that reduces to
        # nothing but "usebig" routes up.
        reply = "You can use big letters for the title."
        self._script_groq([("content", reply)])
        update = _update(1, 10, "سؤال ساده")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.opener.requests), 1)
        self.assertEqual(self.sends[0]["text"], reply)

    def test_plain_answer_passes_through_untouched(self):
        reply = "سلام! امروز چطور می‌تونم کمکت کنم؟"
        self._script_groq([("content", reply)])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(self.sends[0]["text"], reply)

    def test_models_in_requests_come_from_settings(self):
        self._write_settings({"fast_lane": True,
                              "fast_lane_model_small": "custom/small-1",
                              "fast_lane_model_big": "custom/big-9"})
        self._script_groq([("content", "[[USE_BIG]]"),
                           ("content", "جواب")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertTrue(self._attempt(payload))
        self.assertEqual([b["model"] for b in self.opener.bodies()],
                         ["custom/small-1", "custom/big-9"])

    def test_request_carries_curl_user_agent(self):
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertTrue(self._attempt(payload))
        request = self.opener.requests[0]
        self.assertEqual(request.headers.get("User-agent"),
                         "curl/8.5.0")
        self.assertEqual(request.headers.get("Authorization"),
                         "Bearer test-surrogate")
        self.assertEqual(
            request.full_url,
            "https://api.groq.com/openai/v1/chat/completions")


class TestProviderEndpoint(unittest.TestCase):
    def test_default_base_builds_the_groq_endpoint(self):
        self.assertEqual(
            fast_lane._provider_endpoint(fast_lane.DEFAULT_API_BASE),
            ("https://api.groq.com/openai/v1/chat/completions",
             ["api.groq.com"]))

    def test_custom_base_builds_a_custom_endpoint(self):
        self.assertEqual(
            fast_lane._provider_endpoint(
                "https://llm.example.net/v1"),
            ("https://llm.example.net/v1/chat/completions",
             ["llm.example.net"]))

    def test_trailing_slash_and_port(self):
        # The allowed host is the URL's hostname: no port, and
        # a trailing slash on the base never doubles the path.
        self.assertEqual(
            fast_lane._provider_endpoint(
                "https://llm.example.net:8443/v1/"),
            ("https://llm.example.net:8443/v1/chat/completions",
             ["llm.example.net"]))

    def test_malformed_bases_have_no_endpoint(self):
        for junk in (None, "", "not a url", "ftp://example.net/v1",
                     "https://", "example.net/v1"):
            self.assertIsNone(fast_lane._provider_endpoint(junk),
                              repr(junk))


class TestCustomProvider(FastLaneCase):
    """A non-default provider: the call must go to the
    configured base, carry the configured connection's
    surrogate, and derive allowed_hosts from the base — the
    lane is not welded to Groq."""

    def _surrogate(self):
        def record(request, credential_name, *,
                   entry_name="access_token", allowed_hosts):
            self.surrogate_calls.append(
                (credential_name, list(allowed_hosts)))
            request.add_header("Authorization", "Bearer test-surrogate")
        return record

    def setUp(self):
        self.surrogate_calls = []
        super().setUp()

    def _provider_settings(self, **extra):
        data = {"fast_lane": True,
                "fast_lane_api_base": "https://llm.example.net/v1",
                "fast_lane_connection": "custom.other"}
        data.update(extra)
        self._write_settings(data)

    def test_call_goes_to_the_custom_provider(self):
        self._provider_settings()
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(
            self.opener.requests[0].full_url,
            "https://llm.example.net/v1/chat/completions")
        self.assertEqual(self.surrogate_calls,
                         [("custom.other", ["llm.example.net"])])
        self.assertEqual(len(self.sends), 1)

    def test_trailing_slash_base_builds_one_url(self):
        self._provider_settings(
            fast_lane_api_base="https://llm.example.net/v1/")
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(
            self.opener.requests[0].full_url,
            "https://llm.example.net/v1/chat/completions")

    def test_malformed_api_base_falls_back_without_a_call(self):
        self._provider_settings(fast_lane_api_base="not a url")
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.surrogate_calls, [])
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_wrong_scheme_api_base_falls_back_without_a_call(self):
        # A plausible string (so it survives settings) whose
        # shape the endpoint builder rejects: not http(s).
        self._provider_settings(
            fast_lane_api_base="ftp://llm.example.net/v1")
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.surrogate_calls, [])
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_implausible_connection_falls_back_without_a_call(self):
        self._provider_settings(fast_lane_connection="has space")
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.surrogate_calls, [])
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())


class TestAttemptFailures(FastLaneCase):
    def test_disabled_flag_skips_everything(self):
        self._write_settings({"fast_lane": False})
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.sends, [])

    def test_http_500_falls_back(self):
        self._script_groq([("http", 500)])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_timeout_falls_back(self):
        self._script_groq([("raise", urllib.error.URLError("slow"))])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_empty_reply_falls_back(self):
        self._script_groq([("content", "   ")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])

    def test_429_sets_cooldown_and_skips(self):
        self._script_groq([("http", 429), ("content", "جواب")])
        first = _update(1, 10, "سلام")
        self._append_inbox(first)
        self.assertFalse(self._attempt(_payload(first)))
        state = bridge_common.load_json_file(
            os.path.join(self.dir, "fast_lane_state.json"))
        self.assertIsNotNone(state)
        self.assertGreater(state["cooldown_until"], time.time())
        # During the cooldown the lane is skipped without any
        # Groq call at all; the message takes the normal path.
        second = _update(2, 11, "سلام دوباره")
        self._append_inbox(second)
        self.assertFalse(self._attempt(_payload(second)))
        self.assertEqual(len(self.opener.requests), 1)
        self.assertEqual(self.sends, [])

    def test_truncated_reply_falls_back(self):
        # finish_reason "length" means the reply was cut off
        # mid-thought: sending half an answer (and marking the
        # turn handled) would strand the owner with a fragment.
        opener = _FakeOpener([])

        def truncated(request, timeout=None):
            opener.requests.append(request)
            return _FakeResponse({"choices": [{
                "message": {"content": "نیمه‌ی جواب"},
                "finish_reason": "length"}]})

        opener.open = truncated
        patch = mock.patch.object(
            urllib.request, "build_opener", lambda *a, **k: opener)
        patch.start()
        self._patches.append(patch)
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_three_consecutive_failures_park_the_lane(self):
        # The circuit breaker: repeated Groq failures must not
        # tax every message with a doomed call. Three in a row
        # park the lane for a while, like a 429 does.
        self._script_groq([("http", 500), ("http", 500),
                           ("http", 500), ("content", "جواب")])
        for i in range(3):
            update = _update(i + 1, 10 + i, "سلام")
            self._append_inbox(update)
            self.assertFalse(self._attempt(_payload(update)))
        state = bridge_common.load_json_file(
            os.path.join(self.dir, "fast_lane_state.json"))
        self.assertIsNotNone(state)
        self.assertEqual(state.get("reason"), "failure_breaker")
        self.assertGreater(state["cooldown_until"], time.time())
        # Parked: the next message makes no Groq call at all.
        update = _update(4, 13, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(len(self.opener.requests), 3)
        self.assertEqual(self.sends, [])

    def test_a_success_resets_the_failure_streak(self):
        self._script_groq([("http", 500), ("http", 500),
                           ("content", "جواب"),
                           ("http", 500), ("http", 500)])
        results = []
        for i in range(5):
            update = _update(i + 1, 10 + i, "سلام")
            self._append_inbox(update)
            results.append(self._attempt(_payload(update)))
        self.assertEqual(results, [False, False, True, False, False])
        self.assertFalse(fast_lane.in_cooldown(self.dir))
        self.assertEqual(len(self.opener.requests), 5)

    def test_rate_limit_resets_the_failure_streak(self):
        # Round-8 nit: a 429 parks the lane for an hour anyway,
        # so a failure streak kept across it would let a single
        # failure right after the cooldown trip the breaker
        # early. Parking for a rate limit restarts the streak.
        fast_lane.note_failure(self.dir)
        fast_lane.note_failure(self.dir)
        self.assertEqual(fast_lane.failure_streak(self.dir), 2)
        fast_lane.note_rate_limited(self.dir)
        self.assertEqual(fast_lane.failure_streak(self.dir), 0)
        self.assertTrue(fast_lane.in_cooldown(self.dir))

    def test_handled_mark_failure_is_logged_not_silent(self):
        # A failed handled-mark means the scan may wake the
        # agent for an already-answered message; that must be
        # visible in the log, never swallowed (round-7 nit).
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        logs = []
        with mock.patch.object(bridge_common, "append_handled",
                               side_effect=OSError("disk full")):
            self.assertTrue(
                self._attempt(_payload(update), log=logs.append))
        self.assertEqual(len(self.sends), 1)
        self.assertTrue(
            any("handled" in line for line in logs), logs)

    def test_fresh_ack_means_agent_already_owns_it(self):
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)
        bridge_common.append_ack(
            self.handled + ".ack", f"{OWNER}:10")
        self.assertFalse(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_stop_during_call_suppresses_send_and_wake(self):
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = _payload(update)

        def stop_then_answer(request, timeout=None):
            bridge_common.write_stop_marker(
                self.dir, "one", OWNER, 10, [f"{OWNER}:10"])
            return _FakeResponse(_groq_payload("جواب"))

        opener = _FakeOpener([])
        opener.open = stop_then_answer
        patch = mock.patch.object(
            urllib.request, "build_opener", lambda *a, **k: opener)
        patch.start()
        self._patches.append(patch)
        # Answered-for-suppression purposes: no wake, no send,
        # no record — the stop flow owns this message now.
        self.assertTrue(self._attempt(payload))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._records(), [])
        self.assertIn(f"{OWNER}:10", self._handled_keys())


class TestProgressAndBudget(FastLaneCase):
    """Round-7 B4: the lane runs synchronously in the claim
    path, so it must keep the poller's progress promise alive
    while Groq is thinking, and a whole batch of messages
    shares one time budget — a stalled Groq must not stall
    the poll loop (or /stop handling) message after message."""

    def test_progress_is_refreshed_before_each_groq_call(self):
        self._script_groq([("content", "[[USE_BIG]]"),
                           ("content", "جواب کامل")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        windows = []
        self.assertTrue(self._attempt(
            _payload(update), progress=windows.append))
        self.assertEqual(len(windows), 2)
        self.assertTrue(all(
            w >= fast_lane.REQUEST_TIMEOUT for w in windows))

    def test_an_expired_budget_skips_the_lane(self):
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update), budget_deadline=time.time() - 1))
        self.assertEqual(self.opener.requests, [])
        self.assertEqual(self.sends, [])

    def test_budget_running_out_mid_attempt_skips_the_big_call(self):
        clock = {"t": 1000.0}

        class _Clock:
            def time(self):
                return clock["t"]

        opener = _FakeOpener([("content", "[[USE_BIG]]"),
                              ("content", "جواب بزرگ")])
        real_open = opener.open

        def slow_open(request, timeout=None):
            clock["t"] += 30
            return real_open(request, timeout=timeout)

        opener.open = slow_open
        for patch in (
                mock.patch.object(urllib.request, "build_opener",
                                  lambda *a, **k: opener),
                mock.patch.object(fast_lane, "time", _Clock())):
            patch.start()
            self._patches.append(patch)
        update = _update(1, 10, "سؤال")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update), now=1000.0, budget_deadline=1025.0))
        self.assertEqual(len(opener.requests), 1)
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())


class TestContext(FastLaneCase):
    def test_context_includes_history_and_lane_records(self):
        first = _update(1, 10, "سؤال اول")
        self._append_inbox(first)
        self._script_groq([("content", "جواب اول")])
        self.assertTrue(self._attempt(_payload(first)))
        second = _update(2, 11, "سؤال دوم")
        self._append_inbox(second)
        context = fast_lane.build_context(
            self.inbox, OWNER, exclude_message_id=11)
        texts = [turn["content"] for turn in context]
        self.assertEqual(texts, ["سؤال اول", "جواب اول"])
        self.assertEqual([t["role"] for t in context],
                         ["user", "assistant"])

    def test_context_reads_legacy_fast_lane_records(self):
        # Records written before the groq_lane rename keep
        # their context: build_context still reads the old
        # fast_lane / fast_lane_record keys (read-only compat;
        # new records are written under groq_lane only).
        legacy = {"update_id": 1, "fast_lane": True,
                  "fast_lane_record": {
                      "key": f"{OWNER}:10", "chat_id": OWNER,
                      "message_id": 10, "question": "سؤال قدیمی",
                      "answer": "جواب قدیمی",
                      "model": "openai/gpt-oss-20b", "ts": 1.0}}
        with open(self.inbox, "a", encoding="utf-8") as f:
            f.write(json.dumps(legacy, ensure_ascii=False) + "\n")
        context = fast_lane.build_context(self.inbox, OWNER)
        self.assertEqual([t["content"] for t in context],
                         ["سؤال قدیمی", "جواب قدیمی"])

    def test_context_is_capped(self):
        for i in range(10):
            self._append_inbox(_update(i + 1, 100 + i, f"پیام {i}"))
        context = fast_lane.build_context(self.inbox, OWNER)
        self.assertEqual(len(context), fast_lane.MAX_CONTEXT_TURNS)
        self.assertEqual(context[-1]["content"], "پیام 9")


class TestScanSuppression(FastLaneCase):
    def _scan(self):
        payload, _warnings = scan_inbox.scan(
            self.inbox, os.path.join(self.dir, "seen.json"),
            os.path.join(self.dir, "pending.json"), self.handled,
            OWNER)
        return payload

    def test_answered_message_is_never_woken(self):
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        payload = self._scan()
        self.assertEqual(payload["new_messages"], [])
        # The fast-lane record line is a well-formed inbox
        # citizen: the scan must not count it as malformed.
        self.assertFalse(any("malformed" in w
                             for w in payload["warnings"]))

    def test_unanswered_message_still_wakes(self):
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        payload = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)


class TestFastCommand(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.handled = os.path.join(self.dir, "handled.txt")

    def tearDown(self):
        self._tmp.cleanup()

    def _command_payload(self, text, uid=1, mid=10):
        return _payload(_update(uid, mid, text))

    def _stored(self):
        return bridge_common.load_json_file(
            os.path.join(self.dir, "settings.json")) or {}

    def test_fast_is_a_control_command(self):
        payload = self._command_payload("/fast")
        self.assertEqual(payload["parsed_command"], "fast")
        self.assertEqual(payload["gate_class"], "control")
        self.assertEqual(payload["command_class"], "command")
        self.assertIn("fast", bridge_common.CONTROL_COMMANDS)

    def test_fast_never_enters_fast_lane(self):
        payload = self._command_payload("/fast")
        self.assertFalse(fast_lane.eligible(payload, self.dir))

    def test_toggle_turns_on_then_off(self):
        reply = poller.handle_fast_command(
            self.dir, self.handled, self._command_payload("/fast"))
        self.assertTrue(fast_lane.load_settings(self.dir)["enabled"])
        self.assertEqual(self._stored().get("fast_lane"), True)
        self.assertIn(bridge_common.get_string(
            "fast_on", runtime_dir=self.dir), reply)
        reply = poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast", uid=2, mid=11))
        self.assertFalse(fast_lane.load_settings(self.dir)["enabled"])
        self.assertEqual(self._stored().get("fast_lane"), False)
        self.assertIn(bridge_common.get_string(
            "fast_off", runtime_dir=self.dir), reply)

    def test_explicit_on_and_off(self):
        poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast on"))
        self.assertTrue(fast_lane.load_settings(self.dir)["enabled"])
        poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast on", uid=2, mid=11))
        self.assertTrue(fast_lane.load_settings(self.dir)["enabled"])
        poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast off", uid=3, mid=12))
        self.assertFalse(fast_lane.load_settings(self.dir)["enabled"])

    def test_unknown_argument_keeps_state_and_shows_usage(self):
        reply = poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast bogus"))
        self.assertFalse(fast_lane.load_settings(self.dir)["enabled"])
        self.assertNotIn("fast_lane", self._stored())
        self.assertIn(bridge_common.get_string(
            "fast_usage", runtime_dir=self.dir), reply)

    def test_state_survives_a_settings_rewrite(self):
        # An unrelated settings update (the /language path uses
        # the same writer) must not drop the owner's /fast
        # choice.
        poller.handle_fast_command(
            self.dir, self.handled,
            self._command_payload("/fast on"))
        telegram.settings_set(mode="deep", runtime_dir=self.dir)
        self.assertEqual(self._stored().get("fast_lane"), True)
        self.assertTrue(fast_lane.load_settings(self.dir)["enabled"])

    def test_command_is_marked_handled(self):
        poller.handle_fast_command(
            self.dir, self.handled, self._command_payload("/fast"))
        with open(self.handled, encoding="utf-8") as f:
            self.assertIn(f"{OWNER}:10", f.read())

    def test_current_state_comes_from_the_poller_config_path(self):
        # The poll loop judges the lane through the real
        # config path; the /fast handler must read "current"
        # from that same file. Reading the default path
        # instead (where no config lives here) would see the
        # lane as off and toggle it ON — the opposite of the
        # owner's intent.
        config_path = os.path.join(self.dir, "elsewhere.json")
        with open(config_path, "w") as f:
            json.dump({"fast_lane": True}, f)
        poller.handle_fast_command(
            self.dir, self.handled, self._command_payload("/fast"),
            config_path=config_path)
        self.assertEqual(self._stored().get("fast_lane"), False)
        self.assertFalse(fast_lane.load_settings(self.dir)["enabled"])


class TestStylePack(unittest.TestCase):
    """The unification batch: one style pack and one set of
    integrity rules, injected identically into BOTH models'
    prompts. The pack is public repo content (like the
    persona): tone only, no personal detail — identity comes
    from the runtime persona setting. The clichés the pack
    bans are named here, in the test, precisely so the test
    can pin their ABSENCE from the prompts: a small model
    parrots what its prompt quotes, so the pack bans the
    pattern in words and never quotes the phrases."""

    CLICHES = (
        "چطور می‌تونم کمکتون کنم",
        "چطور می‌توانم کمکتان کنم",
        "حاضرم به هر سوالت پاسخ بدم",
        "حاضرم به هر سؤالتان پاسخ دهم",
        "تو رو نمی‌شناسم",
        "شما را نمی‌شناسم",
        "هنوز نمی‌شناسمت",
    )

    def test_style_pack_injected_identically_into_both(self):
        small = fast_lane._small_system_prompt("پرسونای تست")
        big = fast_lane._big_system_prompt("پرسونای تست")
        self.assertIn(fast_lane.STYLE_PACK, small)
        self.assertIn(fast_lane.STYLE_PACK, big)
        # Same pack, same place: right after the persona in
        # both, so neither tier can drift into its own voice.
        self.assertEqual(small.index(fast_lane.STYLE_PACK),
                         big.index(fast_lane.STYLE_PACK))
        self.assertIn(fast_lane.STYLE_PACK,
                      fast_lane.SMALL_SYSTEM_PROMPT)
        self.assertIn(fast_lane.STYLE_PACK,
                      fast_lane.BIG_SYSTEM_PROMPT)

    def test_integrity_rules_injected_into_both(self):
        small = fast_lane._small_system_prompt("پرسونای تست")
        big = fast_lane._big_system_prompt("پرسونای تست")
        self.assertIn(fast_lane._INTEGRITY_RULES, small)
        self.assertIn(fast_lane._INTEGRITY_RULES, big)
        self.assertEqual(small.index(fast_lane._INTEGRITY_RULES),
                         big.index(fast_lane._INTEGRITY_RULES))

    def test_no_forbidden_cliche_in_either_prompt(self):
        for prompt in (fast_lane.SMALL_SYSTEM_PROMPT,
                       fast_lane.BIG_SYSTEM_PROMPT):
            for phrase in self.CLICHES:
                self.assertNotIn(phrase, prompt)

    def test_style_pack_bans_the_pattern_and_shows_examples(self):
        self.assertIn("کلیشه", fast_lane.STYLE_PACK)
        self.assertIn("نمونه‌ی لحن", fast_lane.STYLE_PACK)
        self.assertIn("صاحب: سلام", fast_lane.STYLE_PACK)

    def test_integrity_rules_cover_identity_jokes_contradiction(self):
        rules = fast_lane._INTEGRITY_RULES
        self.assertIn("تو کی هستی", rules)
        self.assertIn("شوخی", rules)
        self.assertIn("ناسازگار", rules)
        self.assertIn("[[ESCALATE]]", rules)


class TestDecisionTails(FastLaneCase):
    """The round-10 leftover tails, closed in the unification
    batch: a tailed USE_BIG hiding behind a preamble, the two
    Cyrillic lookalikes the fold map missed (т, в), and the
    prefix-rule cap boundary."""

    def _assert_small_reply_uses_big(self, reply):
        self._script_groq([("content", reply),
                           ("content", "جواب کامل")])
        update = _update(1, 10, "سؤال سخت")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.opener.requests), 2)
        self.assertEqual(self.sends[0]["text"], "جواب کامل")

    def _assert_small_reply_escalates(self, reply):
        self._script_groq([("content", reply)])
        update = _update(1, 10, "یادآوری کن")
        self._append_inbox(update)
        self.assertFalse(self._attempt(_payload(update)))
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())
        self.assertEqual(self._records(), [])

    def test_use_big_bracketed_after_a_preamble_uses_big(self):
        # Round-10 nit (a): the full-token regex wants the
        # closing brackets right after the word and the
        # reduced letters do not START with "usebig" once a
        # preamble is in front, so this shape reached the
        # owner as answer text.
        self._assert_small_reply_uses_big(
            "Sure! [[USE_BIG: complex]]")

    def test_use_big_bracketed_mid_reply_uses_big(self):
        self._assert_small_reply_uses_big(
            "باشه، این یکی سخته [[USE_BIG: استدلال می‌خواهد]]")

    def test_cyrillic_te_token_escalates(self):
        # The Т below is Cyrillic (U+0422): before the fold
        # map learned т→t, the reduced letters spelled
        # "escalaтe" and the token leaked as an answer.
        self._assert_small_reply_escalates("[[ESCALA\u0422E]]")

    def test_cyrillic_ve_use_big_uses_big(self):
        # The В below is Cyrillic (U+0412): в→b folds the
        # reduced letters to "usebig".
        self._assert_small_reply_uses_big("[[USE_\u0412IG]]")


class TestDecisionBoundaries(unittest.TestCase):
    """The prefix rule's cap, pinned at the exact boundary:
    40 reduced letters still route up, 41 stay an answer.
    A <= flipped to < (or the cap fattened) goes red here."""

    def test_use_big_prefix_at_exactly_40_letters_routes_up(self):
        reply = "USEBIG " + "a" * 34
        self.assertEqual(
            len(fast_lane._decision_letters(reply)), 40)
        self.assertEqual(fast_lane._parse_decision(reply),
                         "use_big")

    def test_use_big_prefix_at_41_letters_stays_an_answer(self):
        reply = "USEBIG " + "a" * 35
        self.assertEqual(
            len(fast_lane._decision_letters(reply)), 41)
        self.assertIsNone(fast_lane._parse_decision(reply))


class TestRichDelivery(FastLaneCase):
    """Lane answers go out the worker's way: a rich message
    that finalizes the thinking draft — or, when the claim
    ceremony had to fall back to a real placeholder message,
    an edit of that placeholder in place. Only a rich
    failure drops to the plain HTML send."""

    def _write_placeholders(self, data):
        with open(os.path.join(self.dir, "placeholders.json"),
                  "w", encoding="utf-8") as f:
            json.dump(data, f)

    def test_answer_is_sent_rich_and_finalizes_the_draft(self):
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.rich_calls), 1)
        call = self.rich_calls[0]
        self.assertEqual(call["chat_id"], OWNER)
        self.assertEqual(call["reply_to"], 10)
        self.assertEqual(call["draft_id"], 10)
        self.assertEqual(self.plain_sends, [])
        self.assertEqual(self.edits, [])
        self.assertEqual(
            self._records()[0]["groq_lane_record"]["answer"],
            "جواب")

    def test_rich_failure_falls_back_to_the_html_send(self):
        self.rich_error = RuntimeError("rich is down")
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.rich_calls), 1)
        self.assertEqual(len(self.plain_sends), 1)
        self.assertEqual(self.plain_sends[0]["text"], "جواب")
        self.assertEqual(self.plain_sends[0]["parse_mode"], "HTML")
        self.assertEqual(self.plain_sends[0]["reply_to"], 10)
        self.assertIn(f"{OWNER}:10", self._handled_keys())
        self.assertEqual(len(self._records()), 1)

    def test_placeholder_message_is_edited_in_place(self):
        # The claim ceremony's draft failed and a real
        # placeholder message went out instead: the lane's
        # answer edits THAT message (the worker's placeholder
        # flow), never a second message next to it.
        self._write_placeholders(
            {f"{OWNER}:10": {"placeholder_message_id": 555}})
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.edits[0]["chat_id"], OWNER)
        self.assertEqual(self.edits[0]["message_id"], 555)
        self.assertEqual(self.edits[0]["text"], "جواب")
        self.assertEqual(self.rich_calls, [])
        self.assertEqual(self.plain_sends, [])

    def test_draft_record_still_sends_the_rich_final(self):
        self._write_placeholders({f"{OWNER}:10": {"draft_id": 10}})
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertEqual(len(self.rich_calls), 1)
        self.assertEqual(self.edits, [])

    def test_stopped_rich_result_suppresses_the_answer(self):
        # The delivery path itself suppressed the send (the
        # turn was stopped between the lane's check and the
        # send): the wake stays suppressed, nothing is
        # recorded, exactly like the plain send's stopped
        # result.
        self.rich_result = {"ok": True,
                            "result": {"stopped": True}}
        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(_payload(update)))
        self.assertIn(f"{OWNER}:10", self._handled_keys())
        self.assertEqual(self._records(), [])


class _OrderOpener(_FakeOpener):
    """A scripted opener that records when the provider is
    actually called, for ceremony-ordering assertions."""

    def __init__(self, script, events):
        super().__init__(script)
        self._events = events

    def open(self, request, timeout=None):
        self._events.append("provider")
        return super().open(request, timeout=timeout)


class TestCeremony(FastLaneCase):
    """The claim-time ceremony: for a message the lane
    actually engages, the poller's ceremony callback fires
    exactly once, before the provider call, so the reaction
    and the thinking draft run while the provider thinks.
    Escalation hands the message back with the ceremony
    already running — the clean handoff."""

    def setUp(self):
        super().setUp()
        # The fake ceremonies below write no placeholder
        # record (except the one test that does), so the
        # delivery must not sit out the record wait.
        patch = mock.patch.object(
            fast_lane, "CEREMONY_RECORD_WAIT_SECS", 0)
        patch.start()
        self._patches.append(patch)

    def _script_ordered(self, script, events):
        opener = _OrderOpener(script, events)
        patch = mock.patch.object(
            urllib.request, "build_opener",
            lambda *a, **k: opener)
        patch.start()
        self._patches.append(patch)
        return opener

    def test_ceremony_fires_once_before_the_provider_call(self):
        events = []

        def ceremony(chat_id, message_id):
            events.append(("ceremony", chat_id, message_id))

        self._script_ordered([("content", "جواب")], events)
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(
            _payload(update), ceremony=ceremony))
        self.assertEqual(events[0], ("ceremony", OWNER, 10))
        self.assertEqual(events[1], "provider")
        self.assertEqual(
            [e for e in events if e != "provider"],
            [("ceremony", OWNER, 10)])

    def test_ceremony_never_fires_when_the_lane_is_off(self):
        self._write_settings({"fast_lane": False})
        self._script_groq([("content", "جواب")])
        calls = []
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update),
            ceremony=lambda c, m: calls.append((c, m))))
        self.assertEqual(calls, [])

    def test_ceremony_never_fires_for_an_ineligible_message(self):
        calls = []
        update = _update(1, 10, "/note سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update),
            ceremony=lambda c, m: calls.append((c, m))))
        self.assertEqual(calls, [])

    def test_ceremony_never_fires_when_the_budget_is_spent(self):
        self._script_groq([("content", "جواب")])
        calls = []
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update),
            ceremony=lambda c, m: calls.append((c, m)),
            budget_deadline=time.time() - 1))
        self.assertEqual(calls, [])

    def test_ceremony_fires_on_the_escalate_handoff(self):
        # Escalate returns False (the wake proceeds), but the
        # ceremony already started: the worker wakes into a
        # draft that is already streaming.
        self._script_groq([("content", "[[ESCALATE]]")])
        calls = []
        update = _update(1, 10, "فایل جزوه‌ام را بفرست")
        self._append_inbox(update)
        self.assertFalse(self._attempt(
            _payload(update),
            ceremony=lambda c, m: calls.append((c, m))))
        self.assertEqual(calls, [(OWNER, 10)])
        self.assertEqual(self.sends, [])
        self.assertEqual(self._handled_keys(), set())

    def test_a_failing_ceremony_never_breaks_the_lane(self):
        def ceremony(chat_id, message_id):
            raise RuntimeError("signal thread died")

        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(
            _payload(update), ceremony=ceremony))
        self.assertEqual(len(self.rich_calls), 1)

    def test_ceremony_placeholder_record_routes_to_the_edit(self):
        # The ceremony ran and its draft failed, so it left a
        # placeholder record: the delivery reads the record
        # and edits the placeholder instead of sending rich.
        def ceremony(chat_id, message_id):
            with open(os.path.join(self.dir, "placeholders.json"),
                      "w", encoding="utf-8") as f:
                json.dump({f"{OWNER}:10":
                           {"placeholder_message_id": 555}}, f)

        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        self.assertTrue(self._attempt(
            _payload(update), ceremony=ceremony))
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.edits[0]["message_id"], 555)
        self.assertEqual(self.rich_calls, [])

    def test_delivery_waits_for_a_late_ceremony_record(self):
        # The ceremony's signal thread writes its placeholder
        # record a beat after the ceremony starts, and the
        # provider answers faster than that. The delivery
        # waits for the record (bounded by
        # CEREMONY_RECORD_WAIT_SECS) and still lands on the
        # placeholder edit instead of racing past it with a
        # fresh rich send.
        def ceremony(chat_id, message_id):
            def write_late():
                time.sleep(0.1)
                with open(os.path.join(
                        self.dir, "placeholders.json"),
                        "w", encoding="utf-8") as f:
                    json.dump({f"{OWNER}:10":
                               {"placeholder_message_id": 555}}, f)

            threading.Thread(target=write_late).start()

        self._script_groq([("content", "جواب")])
        update = _update(1, 10, "سلام")
        self._append_inbox(update)
        with mock.patch.object(
                fast_lane, "CEREMONY_RECORD_WAIT_SECS", 2.0):
            self.assertTrue(self._attempt(
                _payload(update), ceremony=ceremony))
        self.assertEqual(len(self.edits), 1)
        self.assertEqual(self.edits[0]["message_id"], 555)
        self.assertEqual(self.rich_calls, [])


class TestPollerCeremony(unittest.TestCase):
    """The poller side of the ceremony: the lane's callback
    records the key (so the signal loop will not start a
    second ceremony for a handed-back message) and starts
    the normal signal — reaction, thinking draft, keeper,
    watchdog — with the placeholder flow on."""

    def test_lane_ceremony_records_and_signals(self):
        signalled = set()
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(
                    poller, "signal_async") as fake_signal:
                poller._lane_ceremony(
                    signalled, OWNER, 10, d, None)
        self.assertEqual(signalled, {f"{OWNER}:10"})
        fake_signal.assert_called_once_with(
            OWNER, 10, d, None, with_placeholder=True)


if __name__ == "__main__":
    unittest.main()
