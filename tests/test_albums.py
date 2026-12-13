"""Tests for the multi-message audit fixes: grouped sends
(send_album / media groups), bridge-side file splitting, chunk
numbering, the single stop notice, inbound album grouping in
the scan, and message deletion.

One answer must not scatter across many messages when Telegram
offers a grouped form, and one event (a stop, an album) must
produce exactly one wake/notice. Network calls are mocked."""
import json
import os
import shutil
import sys
import tempfile
import time
import unittest
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "poller"))
sys.path.insert(0, os.path.join(HERE, "..", "bin"))
import bridge_common as bc  # noqa: E402
import poller  # noqa: E402
import scan_inbox  # noqa: E402
import telegram  # noqa: E402

OWNER = 111111111
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32


def cleanup_tmpdir(tmp):
    """Deterministic teardown (round-4 review S-5): a flaky
    TemporaryDirectory.cleanup() — a file vanished or still
    open under it — must never fail the test it served.
    Best-effort remove, never raise."""
    try:
        tmp.cleanup()
    except Exception:  # noqa: BLE001 - teardown must not fail
        shutil.rmtree(tmp.name, ignore_errors=True)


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

    def _mock_media(self, ok=True):
        def _fake(method, fields, items, timeout=120):
            reals = [os.path.realpath(i["path"]) for i in items]
            return {"ok": ok, "result": [{"message_id": 1}]}, reals
        return mock.patch.object(
            telegram, "call_multipart_media",
            side_effect=_fake)


class TestSendAlbum(AlbumCase):
    def test_album_is_one_media_group_caption_on_first(self):
        doc = self._write("a.bin", b"doc-bytes")
        pic = self._write("b.png", PNG)
        with self._mock_media() as m:
            out = telegram.send_album(OWNER, [doc, pic],
                                      caption="the files")
        self.assertTrue(out["ok"])
        method, fields, items = m.call_args[0][0], m.call_args[0][1], \
            m.call_args[0][2]
        self.assertEqual(method, "sendMediaGroup")
        media = json.loads(fields["media"])
        # Round-2 review B1: a mixed group must be homogeneous
        # (Telegram rejects photo+document groups), so both
        # items travel as documents.
        self.assertEqual([e["type"] for e in media],
                         ["document", "document"])
        self.assertEqual(media[0]["media"], "attach://file0")
        self.assertEqual(media[1]["media"], "attach://file1")
        self.assertEqual(media[0]["caption"], "the files")
        self.assertNotIn("caption", media[1])
        self.assertEqual(len(items), 2)

    def test_album_rejects_one_and_eleven_items(self):
        doc = self._write("a.bin", b"x")
        with self.assertRaises(ValueError):
            telegram.send_album(OWNER, [doc])
        with self.assertRaises(ValueError):
            telegram.send_album(OWNER, [doc] * 11)

    def test_album_rejects_file_outside_send_dirs(self):
        outside = os.path.join(self.tmp.name, "evil.bin")
        with open(outside, "wb") as f:
            f.write(b"x")
        doc = self._write("a.bin", b"x")
        with self._mock_media():
            with self.assertRaises(ValueError):
                telegram.send_album(OWNER, [doc, outside])

    def test_album_rejects_oversize_document(self):
        big = self._write("big.bin", b"x" * 64)
        small = self._write("small.bin", b"x")
        with mock.patch.object(telegram, "MAX_DOCUMENT_BYTES", 32):
            with self.assertRaises(ValueError):
                telegram.send_album(OWNER, [big, small])

    def test_album_documents_deleted_photos_kept(self):
        doc = self._write("a.bin", b"doc")
        pic = self._write("b.png", PNG)
        with self._mock_media():
            telegram.send_album(OWNER, [doc, pic])
        self.assertFalse(os.path.exists(doc))
        self.assertTrue(os.path.exists(pic))

    def test_album_suppressed_for_stopped_reply_to(self):
        bc.write_stop_marker(self.runtime, "current", OWNER, 12,
                             [f"{OWNER}:10"])
        doc = self._write("a.bin", b"doc")
        pic = self._write("b.png", PNG)
        with self._mock_media() as m, mock.patch.object(
                telegram, "send_text") as notice:
            out = telegram.send_album(OWNER, [doc, pic],
                                      reply_to=10)
        self.assertEqual(out["result"], {"stopped": True})
        m.assert_not_called()
        notice.assert_called_once()


class TestMultipartMediaWire(AlbumCase):
    def test_media_group_body_carries_all_files(self):
        doc = self._write("a.bin", b"doc-bytes")
        pic = self._write("b.png", PNG)
        captured = {}

        def _open(request, timeout=0):
            # Round-5 review S-6: the body is a spooled stream
            # closed once the request returns — read it here,
            # while the transport holds it.
            captured["body"] = request.data.read()
            captured["ctype"] = request.headers.get("Content-type")
            response = mock.MagicMock()
            # The shared read_json_response reads in chunks
            # until an empty read: model that, or it loops.
            response.read.side_effect = [
                json.dumps({"ok": True, "result": []}).encode(),
                b""]
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        opener = mock.MagicMock()
        opener.open.side_effect = _open
        items = [{"field": "file0", "path": doc, "kind": "document"},
                 {"field": "file1", "path": pic, "kind": "photo"}]
        fields = {"chat_id": OWNER,
                  "media": json.dumps(
                      [{"type": "document", "media": "attach://file0"},
                       {"type": "photo", "media": "attach://file1"}])}
        with mock.patch.object(urllib.request, "build_opener",
                               return_value=opener):
            result, reals = telegram.call_multipart_media(
                "sendMediaGroup", fields, items)
        self.assertTrue(result["ok"])
        body = captured["body"]
        self.assertIn(b"doc-bytes", body)
        self.assertIn(PNG[:8], body)
        self.assertIn(b'name="file0"', body)
        self.assertIn(b'name="file1"', body)
        self.assertEqual(len(reals), 2)


class TestSplit(AlbumCase):
    def test_split_parts_reassemble(self):
        data = bytes(range(256)) * 10000
        src = self._write("big.bin", data)
        parts = telegram.split_outbox_file(
            src, part_bytes=bc.MIN_PART_BYTES)
        self.assertEqual(len(parts), 3)
        joined = b"".join(open(p, "rb").read() for p in parts)
        self.assertEqual(joined, data)
        self.assertEqual(
            [os.path.basename(p) for p in parts],
            ["big.bin.part1", "big.bin.part2", "big.bin.part3"])

    def test_split_rejects_outside_and_symlink(self):
        outside = os.path.join(self.tmp.name, "x.bin")
        with open(outside, "wb") as f:
            f.write(b"x")
        with self.assertRaises(ValueError):
            telegram.split_outbox_file(outside)
        target = self._write("real.bin", b"x")
        link = os.path.join(self.send_dir, "link.bin")
        os.symlink(target, link)
        with self.assertRaises(ValueError):
            telegram.split_outbox_file(link)

    def test_split_file_parts_rejects_bad_size(self):
        src = self._write("a.bin", b"xyz")
        with self.assertRaises(ValueError):
            bc.split_file_parts(src, 0)


class TestDeleteMessage(AlbumCase):
    def test_delete_message_calls_api(self):
        with mock.patch.object(
                telegram, "call",
                return_value={"ok": True, "result": True}) as m:
            out = telegram.delete_message(OWNER, 77)
        self.assertTrue(out["ok"])
        self.assertEqual(m.call_args[0][0], "deleteMessage")
        self.assertEqual(m.call_args[0][1],
                         {"chat_id": OWNER, "message_id": 77})


class TestChunkNumbering(AlbumCase):
    def _sent_texts(self, text):
        texts = []

        def _fake(method, params=None, timeout=30, **kw):
            texts.append(params["text"])
            return {"ok": True, "result": {"message_id": 1}}
        with mock.patch.object(telegram, "call", side_effect=_fake):
            telegram.send_text(OWNER, text)
        return texts

    def test_long_plain_text_chunks_are_numbered(self):
        texts = self._sent_texts("word " * 2000)
        self.assertGreater(len(texts), 1)
        for i, chunk in enumerate(texts):
            self.assertTrue(
                chunk.startswith("(%d/%d) " % (i + 1, len(texts))),
                chunk[:20])
            self.assertLessEqual(len(chunk), 4096)

    def test_short_text_is_not_numbered(self):
        self.assertEqual(self._sent_texts("hello"), ["hello"])


class TestStopNoticeDedupe(AlbumCase):
    def setUp(self):
        super().setUp()
        bc.write_stop_marker(self.runtime, "current", OWNER, 12,
                             [f"{OWNER}:10"])

    def test_helper_sends_once_then_skips(self):
        sent = []
        with mock.patch.object(
                telegram, "send_text",
                side_effect=lambda c, t, **kw: sent.append(t)):
            first = telegram._send_stop_notice(OWNER, reply_to=10)
            second = telegram._send_stop_notice(OWNER, reply_to=10)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(len(sent), 1)

    def test_poller_send_marks_keys_and_blocks_helper(self):
        with mock.patch.object(
                poller.telegram, "call",
                return_value={"ok": True, "result": {}}) as m:
            poller._send_stop_notice(
                OWNER, 12, os.path.join(self.runtime, "log.txt"),
                runtime_dir=self.runtime, stopped=[f"{OWNER}:10"])
        m.assert_called_once()
        self.assertTrue(
            bc.stop_notice_sent(self.runtime, f"{OWNER}:10"))
        with mock.patch.object(telegram, "send_text") as notice:
            self.assertFalse(
                telegram._send_stop_notice(OWNER, reply_to=10))
        notice.assert_not_called()

    def test_poller_skips_when_helper_already_sent(self):
        bc.mark_stop_notice_sent(self.runtime, [f"{OWNER}:10"])
        with mock.patch.object(poller.telegram, "call") as m:
            poller._send_stop_notice(
                OWNER, 12, os.path.join(self.runtime, "log.txt"),
                runtime_dir=self.runtime, stopped=[f"{OWNER}:10"])
        m.assert_not_called()

    def test_marker_write_preserves_notice_keys(self):
        bc.mark_stop_notice_sent(self.runtime, [f"{OWNER}:10"])
        bc.write_stop_marker(self.runtime, "all", OWNER, 13,
                             [f"{OWNER}:11"])
        self.assertTrue(
            bc.stop_notice_sent(self.runtime, f"{OWNER}:10"))
        self.assertFalse(
            bc.stop_notice_sent(self.runtime, f"{OWNER}:11"))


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


class TestScanAlbumGrouping(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.runtime = d
        self.inbox = os.path.join(d, "inbox.jsonl")
        self.handled = os.path.join(d, "handled.txt")
        open(self.handled, "w").close()
        with open(self.inbox, "w") as f:
            for upd in (_photo(1, 10, "g1", "f1"),
                        _photo(2, 11, "g1", "f2"),
                        _photo(3, 12, "g1", "f3", "look")):
                f.write(json.dumps(upd) + "\n")

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def _scan(self):
        return scan_inbox.scan(
            self.inbox, os.path.join(self.runtime, "seen.json"),
            os.path.join(self.runtime, "pending.json"),
            self.handled, OWNER, retry_after=600)

    def test_album_wakes_once_with_all_items(self):
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        entry = payload["new_messages"][0]
        self.assertEqual(entry["media_group_count"], 3)
        self.assertEqual(
            [i["message_id"] for i in entry["media_group_items"]],
            [10, 11, 12])
        self.assertEqual(
            entry["media_group_keys"],
            [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12"])
        self.assertEqual(
            entry["media_group_items"][2]["caption"], "look")

    def test_siblings_leave_pending_with_primary(self):
        self._scan()
        # The worker answers the whole album via the primary key.
        with open(self.handled, "a") as f:
            f.write(f"{OWNER}:10\n")
        payload, _w = self._scan()
        self.assertEqual(payload["new_messages"], [])
        self.assertEqual(payload["pending"], 0)

    def test_classify_carries_media_group_id(self):
        _kind, payload = bc.classify(_photo(1, 10, "g9", "f1"), OWNER)
        self.assertEqual(payload["media_group_id"], "g9")


if __name__ == "__main__":
    unittest.main()
