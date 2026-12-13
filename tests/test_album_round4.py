"""Regression tests for the round-4 Claude review of the
albums batch (B-1, B-2, S-1..S-7).

B-1: the HTML-caption plain-text retry in send_album never
fired — the dimensions check read the HTTPError body first
and the parse check then saw an empty stream. The body is
now read once and both conditions test the cached text.
B-2: cross-scan attach worked only for ONE late sibling —
two or more late items in one scan merged among themselves
into a second album turn. They now all attach to the
pending primary and emit ONE album-update wake.
S-1: a late sibling made the helper claim a key the poller
never recorded and send a second stop notice for the same
album. Group-claim expansion now covers only keys the stop
marker recorded.
S-2: the 600 MB test only counted sent parts; it now
asserts exact order and identity (fixed in
test_album_round3.py).
S-3: the dimensions-retry test now asserts caption and
attach placement, not just the wire types.
S-4: later album groups now carry reply_to, so a /stop
landing between groups suppresses them too.
S-5: teardowns are deterministic (cleanup_tmpdir never
raises).
S-6: multipart file reads are chunked (no whole-file
temporary copy).
S-7: the 100 MB cap is worded as a per-group cap
everywhere (see TestCapWordingConsistency).
Network calls are mocked."""
import io
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "poller"))
sys.path.insert(0, os.path.join(HERE, "..", "bin"))
import bridge_common as bc  # noqa: E402
import poller  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402
from test_album_round3 import cleanup_tmpdir  # noqa: E402

OWNER = 111111111
MB = 1024 * 1024
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
REPO = os.path.dirname(HERE)


class AlbumCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.send_dir = os.path.join(self.tmp.name, "send")
        os.makedirs(self.send_dir)
        self.runtime = os.path.join(self.tmp.name, "runtime")
        os.makedirs(self.runtime)
        self._env = mock.patch.dict(os.environ, {
            "TELEGRAM_SEND_PATHS": self.send_dir,
            "BRIDGE_DIR": self.runtime})
        self._env.start()
        self._token = mock.patch.object(
            telegram, "get_token", return_value="TESTTOKEN")
        self._token.start()

    def tearDown(self):
        try:
            self._token.stop()
        finally:
            try:
                self._env.stop()
            finally:
                cleanup_tmpdir(self.tmp)

    def _write(self, name, data):
        path = os.path.join(self.send_dir, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def _sparse(self, name, size):
        path = os.path.join(self.send_dir, name)
        with open(path, "wb") as f:
            f.truncate(size)
        return path

    def _mock_media(self, ok=True):
        calls = []

        def _fake(method, fields, items, timeout=120):
            calls.append((method, fields, [
                (i["path"], os.path.getsize(i["path"]))
                for i in items]))
            return {"ok": ok, "result": [{"message_id": 1}]}, \
                [os.path.realpath(i["path"]) for i in items]
        return mock.patch.object(
            telegram, "call_multipart_media", side_effect=_fake), calls


def _error_body(description):
    return json.dumps({
        "ok": False, "error_code": 400,
        "description": "Bad Request: " + description,
    }).encode()


class TestCaptionParseRetry(AlbumCase):
    """B-1: an entity-parse rejection of an all-photo album's
    HTML caption must retry once as plain text — and S-3:
    the dimensions retry must keep the caption (sanitized
    HTML) on the first item with the attach mapping intact."""

    def test_caption_parse_error_retries_plain_text(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        caption = "<b>bold</b> caption"
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    "https://api.telegram.org/x", 400,
                    "Bad Request", {},
                    io.BytesIO(_error_body("can't parse entities")))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake):
            result = telegram.send_album(
                OWNER, [p1, p2], caption=caption, parse_mode="HTML")
        self.assertTrue(result.get("ok"))
        self.assertEqual(len(attempts), 2)
        media = json.loads(attempts[1][0]["media"])
        # The retry is plain text: the caption is stripped of
        # its HTML and no parse_mode rides along.
        self.assertEqual(media[0].get("caption"), "bold caption")
        self.assertNotIn("parse_mode", media[0])
        # Attach placement: every media entry names its file.
        self.assertEqual([e["media"] for e in media],
                         ["attach://file0", "attach://file1"])
        self.assertEqual([e["type"] for e in media],
                         ["photo", "photo"])

    def test_dimensions_retry_keeps_caption_and_attach_map(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        caption = "<b>bold</b> caption"
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    "https://api.telegram.org/x", 400,
                    "Bad Request", {},
                    io.BytesIO(_error_body(
                        "PHOTO_INVALID_DIMENSIONS")))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake):
            result = telegram.send_album(
                OWNER, [p1, p2], caption=caption, parse_mode="HTML")
        self.assertTrue(result.get("ok"))
        self.assertEqual(len(attempts), 2)
        media = json.loads(attempts[1][0]["media"])
        self.assertEqual([e["type"] for e in media],
                         ["document", "document"])
        self.assertEqual([e["media"] for e in media],
                         ["attach://file0", "attach://file1"])
        # The caption survives the retry as sanitized HTML on
        # the first item only.
        self.assertEqual(media[0].get("caption"),
                         telegram.sanitize_html(caption))
        self.assertEqual(media[0].get("parse_mode"), "HTML")
        self.assertNotIn("caption", media[1])


def _photo(update_id, message_id, group, file_id, caption=""):
    msg = {"message_id": message_id, "date": int(time.time()),
           "from": {"id": OWNER, "is_bot": False},
           "chat": {"id": OWNER, "type": "private"},
           "photo": [{"file_id": file_id, "width": 10,
                      "height": 10}],
           "media_group_id": group}
    if caption:
        msg["caption"] = caption
    return {"update_id": update_id, "message": msg}


class ScanCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.runtime = d
        self.inbox = os.path.join(d, "inbox.jsonl")
        self.handled = os.path.join(d, "handled.txt")
        open(self.handled, "w").close()
        open(self.inbox, "w").close()

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _append(self, *updates):
        with open(self.inbox, "a") as f:
            for upd in updates:
                f.write(json.dumps(upd) + "\n")

    def _scan(self):
        return scan_inbox.scan(
            self.inbox, os.path.join(self.runtime, "seen.json"),
            os.path.join(self.runtime, "pending.json"),
            self.handled, OWNER, retry_after=600)


class TestMultiLateAlbumAttach(ScanCase):
    """B-2: TWO late siblings in one scan must not form a
    second album turn — they all attach to the pending
    primary and arrive in ONE album-update wake."""

    def test_two_late_siblings_one_update_wake(self):
        self._append(_photo(1, 10, "g1", "f1"),
                     _photo(2, 11, "g1", "f2"))
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        # Two siblings arrive together, after the primary
        # was already woken.
        self._append(_photo(3, 12, "g1", "f3"),
                     _photo(4, 13, "g1", "f4"))
        payload, _w = self._scan()
        updates = [m for m in payload["new_messages"]
                   if m.get("media_group_update")]
        self.assertEqual(len(updates), 1,
                         "expected exactly one album-update wake")
        update = updates[0]
        self.assertEqual(
            [i["message_id"]
             for i in update["media_group_new_items"]], [12, 13])
        self.assertEqual(
            [i["message_id"] for i in update["media_group_items"]],
            [10, 11, 12, 13])
        self.assertEqual(
            update["media_group_keys"],
            [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12",
             f"{OWNER}:13"])
        # No second album turn: no wake carries the group
        # without the update flag.
        plain = [m for m in payload["new_messages"]
                 if m.get("media_group_id") == "g1"
                 and not m.get("media_group_update")]
        self.assertEqual(plain, [])


class TestLateSiblingStopNotice(AlbumCase):
    """S-1: a late sibling must not earn the helper a second
    stop notice for an album the poller already stopped."""

    def _write_inbox(self, count=4):
        with open(os.path.join(self.runtime, "inbox.jsonl"),
                  "w") as f:
            for n in range(count):
                f.write(json.dumps(_photo(
                    n + 1, 10 + n, "g1", "f%d" % (n + 1))) + "\n")

    def test_no_second_notice_for_late_sibling(self):
        keys = [f"{OWNER}:{mid}" for mid in (10, 11, 12)]
        self._write_inbox()
        bc.write_stop_marker(self.runtime, "current", OWNER, 99,
                             keys)
        # The poller already claimed and sent the notice.
        self.assertEqual(
            bc.claim_stop_notice(self.runtime, keys), keys)
        with mock.patch.object(
                telegram, "send_text") as send_text:
            sent = telegram._send_stop_notice(OWNER, reply_to=10)
        self.assertFalse(sent)
        send_text.assert_not_called()

    def test_helper_sends_the_one_notice_when_poller_has_not(self):
        keys = [f"{OWNER}:{mid}" for mid in (10, 11, 12)]
        self._write_inbox()
        bc.write_stop_marker(self.runtime, "current", OWNER, 99,
                             keys)
        # The poller has not claimed yet: the helper claims
        # the recorded group keys and sends exactly one.
        with mock.patch.object(
                telegram, "send_text",
                return_value={"ok": True}) as send_text:
            sent = telegram._send_stop_notice(OWNER, reply_to=10)
        self.assertTrue(sent)
        self.assertEqual(send_text.call_count, 1)


class TestAlbumGroupsReplyTo(AlbumCase):
    """S-4: every album group carries reply_to, so a /stop
    landing between groups suppresses the later ones too."""

    def test_every_group_carries_reply_to(self):
        parts = [self._sparse("p%d.bin" % n, 32 * MB)
                 for n in range(5)]
        seen = []
        with mock.patch.object(
                telegram, "send_album",
                side_effect=lambda *a, **k: seen.append(k)
                or {"ok": True, "result": []}):
            telegram.send_album_groups(OWNER, parts, reply_to=10)
        self.assertGreaterEqual(len(seen), 2)
        self.assertTrue(all(k.get("reply_to") == 10 for k in seen))

    def test_stop_between_groups_suppresses_the_rest(self):
        parts = [self._sparse("p%d.bin" % n, 32 * MB)
                 for n in range(5)]
        calls = []

        def _fake(method, fields, items, timeout=120):
            calls.append((fields, items))
            if len(calls) == 1:
                # /stop lands after the first group went out.
                bc.write_stop_marker(
                    self.runtime, "current", OWNER, 99,
                    [f"{OWNER}:10"])
            return {"ok": True, "result": [{"message_id": 1}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}) as send_text:
            results = telegram.send_album_groups(
                OWNER, parts, reply_to=10)
        self.assertEqual(len(calls), 1,
                         "the second group must never be sent")
        self.assertTrue(results[0].get("ok"))
        self.assertEqual(results[1]["result"], {"stopped": True})
        # Exactly one stop notice for the whole answer.
        self.assertEqual(send_text.call_count, 1)


class TestChunkedMultipart(AlbumCase):
    """S-6: file bytes reach the request body via chunked
    reads — the whole file is never held twice. Round-5
    review: the body itself is now a spooled stream, so the
    mock reads it inside the transport call (the stream is
    closed once the request returns)."""

    def test_file_bytes_arrive_without_whole_file_copy(self):
        data = (b"abcdefgh" * 400000)  # ~3.2 MB > one chunk
        doc = self._write("big.bin", data)
        captured = {}

        def _open(request, timeout=0):
            captured["data"] = request.data.read()
            captured["length"] = request.get_header("Content-length")
            captured["is_file"] = hasattr(request.data, "read") \
                and not isinstance(request.data, (bytes, bytearray))
            response = mock.MagicMock()
            response.read.side_effect = [
                json.dumps({"ok": True,
                            "result": {"message_id": 1}}).encode(),
                b""]
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        opener = mock.MagicMock()
        opener.open.side_effect = _open
        with mock.patch.object(urllib.request, "build_opener",
                               return_value=opener):
            telegram.call_multipart(
                "sendDocument", {"chat_id": OWNER}, "document", doc)
        body = captured["data"]
        self.assertTrue(captured["is_file"],
                        "the body must be a file-like stream")
        self.assertEqual(body.count(data), 1)
        self.assertIn(b"big.bin", body)
        self.assertEqual(int(captured["length"]), len(body))


class TestDeterministicTeardown(unittest.TestCase):
    """S-5: cleanup_tmpdir never raises, even when the
    directory is already gone."""

    def test_cleanup_tolerates_missing_dir(self):
        tmp = tempfile.TemporaryDirectory()
        shutil.rmtree(tmp.name)
        cleanup_tmpdir(tmp)  # must not raise

    def test_cleanup_tolerates_cleanup_error(self):
        # The real flake: cleanup() itself raising (a file
        # still open under the dir) — the fallback must
        # remove the dir and never propagate the error.
        tmp = tempfile.TemporaryDirectory()
        with mock.patch.object(
                tempfile.TemporaryDirectory, "cleanup",
                side_effect=OSError("boom")):
            cleanup_tmpdir(tmp)  # must not raise
        self.assertFalse(os.path.exists(tmp.name))

    def test_cleanup_tolerates_unreadable_dir(self):
        tmp = tempfile.TemporaryDirectory()
        os.chmod(tmp.name, 0o000)
        try:
            cleanup_tmpdir(tmp)  # must not raise
        finally:
            # Root ignores the mode, so the dir may already
            # be gone; only restore/remove what is left.
            if os.path.exists(tmp.name):
                os.chmod(tmp.name, 0o700)
                shutil.rmtree(tmp.name, ignore_errors=True)


class TestCapWordingConsistency(unittest.TestCase):
    """S-7: the 100 MB cap is worded as a per-group cap
    everywhere — "aggregate" must not survive in the code,
    the worker prompt or the changelog."""

    def _prompt_files(self):
        # Round 17: the worker prompt is split into a core
        # file plus section files; the wording rules cover
        # all of them.
        rels = ["docs/worker-prompt.md"]
        sections = os.path.join(REPO, "docs", "worker-sections")
        if os.path.isdir(sections):
            rels += ["docs/worker-sections/" + name
                     for name in sorted(os.listdir(sections))
                     if name.endswith(".md")]
        return rels

    def test_no_aggregate_wording_left(self):
        for rel in ("bin/telegram.py", "poller/bridge_common.py",
                    "poller/scan_inbox.py", "poller/poller.py",
                    "CHANGELOG.md", *self._prompt_files()):
            with open(os.path.join(REPO, rel),
                      encoding="utf-8") as f:
                # Round-5 review S-7: case-insensitive — the
                # capital-A "Aggregate cap" comment survived
                # the case-sensitive check.
                self.assertNotIn("aggregate", f.read().lower(), rel)

    def test_per_group_cap_wording_present(self):
        with open(os.path.join(REPO, "bin", "telegram.py"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertIn("per-group cap", text)
        prompt_text = ""
        for rel in self._prompt_files():
            with open(os.path.join(REPO, rel),
                      encoding="utf-8") as f:
                prompt_text += f.read()
        self.assertIn("per-group cap", prompt_text)


if __name__ == "__main__":
    unittest.main()
