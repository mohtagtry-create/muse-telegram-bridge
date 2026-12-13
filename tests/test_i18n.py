"""Tests for the bot-language system (locales, /language,
/version) and the localized fixed strings.

The bot's fixed strings live in locales/<code>.json; the active
language is chosen at install time (config.json) and changed
with /language (settings.json wins). Everything is read
dynamically, locked mode never blocks the control commands,
and a missing key falls back en -> fa -> the key itself.
"""
import json
import os
import sys
import tempfile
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
    import time
    return {"update_id": update_id, "message": {
        "message_id": message_id, "date": int(time.time()),
        "from": {"id": OWNER, "is_bot": False, "first_name": "Owner"},
        "chat": {"id": OWNER, "type": "private"}, "text": text}}


def _write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)


class TestNormalizeLanguage(unittest.TestCase):
    def test_valid_codes(self):
        self.assertEqual(bc.normalize_language("EN"), "en")
        self.assertEqual(bc.normalize_language(" en_US "), "en-us")
        self.assertEqual(bc.normalize_language("fa"), "fa")

    def test_invalid_codes_rejected(self):
        for bad in ("", "../en", "e", "english!", "en/us", None, 5,
                    {"x": 1}):
            self.assertIsNone(bc.normalize_language(bad), repr(bad))


class TestLocaleFiles(unittest.TestCase):
    def test_fa_and_en_available_and_complete(self):
        available = bc.available_languages()
        self.assertIn("fa", available)
        self.assertIn("en", available)
        fa = bc.load_locale("fa")
        en = bc.load_locale("en")
        self.assertEqual(set(fa), set(en))
        for key, value in fa.items():
            if isinstance(value, str):
                self.assertTrue(value, key)
        self.assertEqual(fa["stopped_notice"], "⏹ متوقف شد")
        self.assertEqual(en["stopped_notice"], "⏹ Stopped")

    def test_requested_language_wins_over_fallbacks(self):
        # Asking for fa must not let en paint over it (and the
        # reverse): the requested language is applied last.
        self.assertEqual(bc.load_locale("fa")["language_name"],
                         "فارسی")
        self.assertEqual(bc.load_locale("en")["language_name"],
                         "English")

    def test_partial_locale_falls_back_to_en_then_fa(self):
        with tempfile.TemporaryDirectory() as d:
            # A real locales dir always carries the shipped
            # fa/en files; the partial locale joins them there.
            for code in ("fa", "en"):
                with open(os.path.join(
                        bc.locales_dir(), code + ".json"),
                        encoding="utf-8") as f:
                    _write_json(os.path.join(d, code + ".json"),
                                json.load(f))
            _write_json(os.path.join(d, "de.json"),
                        {"stopped_notice": "⏹ Gestoppt"})
            self.assertEqual(
                bc.get_string("stopped_notice", language="de",
                              directory=d),
                "⏹ Gestoppt")
            # A key de lacks resolves through the fallback chain
            # (en is complete, so it answers before fa).
            self.assertEqual(
                bc.get_string("version_text", language="de",
                              directory=d, version="1.0"),
                bc.get_string("version_text", language="en",
                              version="1.0"))

    def test_missing_key_resolves_to_key_itself(self):
        self.assertEqual(bc.get_string("no_such_key", language="en"),
                         "no_such_key")

    def test_new_locale_file_picked_up_without_restart(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertNotIn(
                "de", bc.available_languages(directory=d))
            _write_json(os.path.join(d, "de.json"),
                        {"stopped_notice": "⏹ Gestoppt"})
            self.assertIn("de", bc.available_languages(directory=d))
            self.assertEqual(
                bc.get_string("stopped_notice", language="de",
                              directory=d),
                "⏹ Gestoppt")


class TestCurrentLanguage(unittest.TestCase):
    def test_precedence_settings_over_config_over_default(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(bc.current_language(d), "fa")
            _write_json(os.path.join(d, "config.json"),
                        {"chat_id": OWNER, "language": "en"})
            self.assertEqual(bc.current_language(d), "en")
            _write_json(os.path.join(d, "settings.json"),
                        {"mode": "short", "locked": False,
                         "language": "fa"})
            self.assertEqual(bc.current_language(d), "fa")

    def test_invalid_stored_value_falls_through(self):
        with tempfile.TemporaryDirectory() as d:
            _write_json(os.path.join(d, "config.json"),
                        {"chat_id": OWNER, "language": "en"})
            _write_json(os.path.join(d, "settings.json"),
                        {"language": "../evil"})
            self.assertEqual(bc.current_language(d), "en")


class TestControlGate(unittest.TestCase):
    def test_language_and_version_are_control(self):
        for text in ("/language", "/language en", "/version"):
            _cmd, _args, cls, gate = bc.parse_typed_command(text)
            self.assertEqual((cls, gate), ("command", "control"),
                             text)

    def test_locked_mode_never_blocks_language_or_version(self):
        for text in ("/language en", "/version"):
            _cmd, _args, cls, gate = bc.parse_typed_command(
                text, locked=True)
            self.assertEqual((cls, gate), ("command", "control"),
                             text)


class LanguageRuntimeCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = self.tmp.name
        self.handled = os.path.join(self.d, "handled.txt")
        open(self.handled, "w").close()
        _write_json(os.path.join(self.d, "config.json"),
                    {"chat_id": OWNER, "language": "fa"})

    def tearDown(self):
        self.tmp.cleanup()

    def _payload(self, text, message_id=42):
        _kind, payload = bc.classify(
            _msg(1, message_id, text), OWNER)
        return payload


class TestLanguageCommand(LanguageRuntimeCase):
    def test_no_arg_reports_current_and_available(self):
        reply = poller.handle_language_command(
            self.d, self.handled, self._payload("/language"))
        self.assertIn("فارسی", reply)
        self.assertIn("fa", reply)
        self.assertIn("en", reply)
        # Mechanical: the command itself is handled, never woken.
        with open(self.handled) as f:
            self.assertIn(f"{OWNER}:42", f.read())

    def test_change_to_en_persists_and_replies_in_en(self):
        with mock.patch.object(telegram, "set_commands",
                               return_value={"ok": True}) as sc:
            reply = poller.handle_language_command(
                self.d, self.handled, self._payload("/language en"))
        self.assertIn("English", reply)
        sc.assert_called_once()
        settings = bc.load_json_file(
            os.path.join(self.d, "settings.json"))
        self.assertEqual(settings["language"], "en")
        self.assertEqual(bc.current_language(self.d), "en")

    def test_unknown_code_refused_and_language_kept(self):
        reply = poller.handle_language_command(
            self.d, self.handled, self._payload("/language xx"))
        self.assertIn("xx", reply)
        self.assertEqual(bc.current_language(self.d), "fa")
        self.assertFalse(os.path.exists(
            os.path.join(self.d, "settings.json")))

    def test_unknown_code_is_escaped_in_reply(self):
        # The control replies are sent with HTML parse mode:
        # the echoed unknown code is owner-typed text and must
        # never reach the message as live markup.
        reply = poller.handle_language_command(
            self.d, self.handled,
            self._payload("/language <b>xx</b>"))
        self.assertIn("&lt;b&gt;xx&lt;/b&gt;", reply)
        self.assertNotIn("<b>xx</b>", reply)
        self.assertEqual(bc.current_language(self.d), "fa")


class TestVersionCommand(LanguageRuntimeCase):
    def test_version_reply_and_handled(self):
        reply = poller.handle_version_command(
            self.d, self.handled, self._payload("/version"))
        self.assertIn(bc.bridge_version(), reply)
        self.assertNotEqual(bc.bridge_version(), "unknown")
        with open(self.handled) as f:
            self.assertIn(f"{OWNER}:42", f.read())


class TestLocalizedFixedStrings(unittest.TestCase):
    def test_bot_commands_localized(self):
        en = telegram.bot_commands("en")
        names = [c["command"] for c in en]
        self.assertIn("language", names)
        self.assertIn("version", names)
        by_name = {c["command"]: c["description"] for c in en}
        self.assertEqual(by_name["stop"], "Stop the work in progress")
        self.assertEqual(telegram.bot_commands("fa"),
                         telegram.BOT_COMMANDS)

    def test_menus_localized(self):
        en = telegram.menus("en")
        texts = [b["text"] for row in
                 en["main"]["inline_keyboard"] for b in row]
        self.assertIn("📅 Today", texts)
        self.assertIs(telegram.menus("fa"), telegram.MENUS)

    def test_stop_notice_follows_language(self):
        with tempfile.TemporaryDirectory() as d:
            _write_json(os.path.join(d, "settings.json"),
                        {"language": "en"})
            with mock.patch.dict(os.environ, {"BRIDGE_DIR": d}):
                self.assertEqual(telegram.stop_notice(), "⏹ Stopped")
                self.assertEqual(telegram.stop_notice(d),
                                 "⏹ Stopped")

    def test_thinking_lines_follow_language(self):
        with tempfile.TemporaryDirectory() as d:
            _write_json(os.path.join(d, "settings.json"),
                        {"language": "en"})
            lines = poller._active_thinking_lines(d)
            self.assertEqual(lines[0][1],
                             "Got your message, working on it")

    def test_settings_set_language_validation(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(ValueError):
                telegram.settings_set(language="xx", runtime_dir=d)
            updated = telegram.settings_set(
                language="en", runtime_dir=d)
            self.assertEqual(updated["language"], "en")
            # An unrelated update must not pin a language into
            # settings when none was stored there.
            _write_json(os.path.join(d, "settings.json"),
                        {"mode": "short", "locked": False})
            telegram.settings_set(mode="deep", runtime_dir=d)
            stored = bc.load_json_file(
                os.path.join(d, "settings.json"))
            self.assertNotIn("language", stored)


class TestScanStampsLanguage(unittest.TestCase):
    def test_wake_entry_carries_language(self):
        with tempfile.TemporaryDirectory() as d:
            inbox = os.path.join(d, "inbox.jsonl")
            seen = os.path.join(d, "seen.json")
            pending = os.path.join(d, "pending.json")
            handled = os.path.join(d, "handled.txt")
            open(handled, "w").close()
            _write_json(os.path.join(d, "settings.json"),
                        {"language": "en"})
            import time
            upd = {"update_id": 1, "message": {
                "message_id": 1, "date": int(time.time()),
                "from": {"id": OWNER, "is_bot": False,
                         "first_name": "Owner"},
                "chat": {"id": OWNER, "type": "private"},
                "text": "hello"}}
            with open(inbox, "w") as f:
                f.write(json.dumps(upd) + "\n")
            payload, _w = scan_inbox.scan(
                inbox, seen, pending, handled, OWNER,
                retry_after=600)
            self.assertEqual(len(payload["new_messages"]), 1)
            self.assertEqual(
                payload["new_messages"][0]["language"], "en")


if __name__ == "__main__":
    unittest.main()
