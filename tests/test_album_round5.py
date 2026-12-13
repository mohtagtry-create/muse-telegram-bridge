"""Regression tests for the round-5 Claude review of the
albums batch (N-1, S-1, S-4, S-6, S-7).

N-1: send_album drained the HTTPError body and re-raised it
empty — the CLI's error printer then showed nothing. The
body is now read only for 400s and the re-raise carries a
rebuilt error whose body is still readable; the same drain
is fixed in send_text, send_photo, send_document, send_voice,
edit_text and http_retry_after.
S-1: a send threaded to a late album item's message_id
escaped the stop — the item's key was never recorded. The
entry check is now group-aware: the stop marker's
media_group_ids suppress sends threaded to any item of the
stopped group.
S-4: the retry inside send_album (and the caption retries in
send_photo, send_document, send_voice) re-checked nothing —
a /stop landing between the first attempt and the retry was
ignored. Retries now re-check the stop marker first.
S-6: the multipart body still accumulated the whole group in
RAM (up to the 100 MB per-group cap). It now streams from a
spooled temp file, with an explicit Content-Length.
S-7: the per-group cap comment still said "Aggregate cap"
(capital A), which the case-sensitive round-4 wording test
missed. The comment is per-group now and the wording test is
case-insensitive.
Network calls are mocked.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
import urllib.error
import urllib.request
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(HERE, "..", "poller"))
sys.path.insert(0, os.path.join(HERE, "..", "bin"))
import bridge_common as bc  # noqa: E402
import telegram  # noqa: E402
from test_album_round4 import AlbumCase, _error_body, _photo, PNG, OWNER  # noqa: E402

REPO = os.path.dirname(HERE)


def _http_error(code, body):
    return urllib.error.HTTPError(
        "https://api.telegram.org/x", code, "Bad Request", {},
        io.BytesIO(body))


class TestRebuiltErrorBody(AlbumCase):
    """N-1: a re-raised HTTPError keeps a readable body."""

    def test_album_400_body_readable_after_reraise(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        body = _error_body("chat not found")

        def _fake(method, fields, items, timeout=120):
            raise _http_error(400, body)

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                telegram.send_album(
                    OWNER, [p1, p2], caption="<b>x</b>",
                    parse_mode="HTML")
        # A 400 that is neither a parse nor a dimensions error
        # is re-raised — and its body must survive the re-raise.
        self.assertEqual(caught.exception.read(), body)

    def test_album_non_400_reraised_untouched(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        body = _error_body("Internal Server Error")

        def _fake(method, fields, items, timeout=120):
            raise _http_error(500, body)

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                telegram.send_album(OWNER, [p1, p2])
        # Non-400s are never inspected: the body is untouched.
        self.assertEqual(caught.exception.read(), body)

    def test_photo_400_body_readable_after_reraise(self):
        p = self._write("a.png", PNG)
        body = _error_body("chat not found")

        def _fake(*args, **kwargs):
            raise _http_error(400, body)

        with mock.patch.object(
                telegram, "call_multipart", side_effect=_fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                telegram.send_photo(
                    OWNER, p, caption="<b>x</b>", parse_mode="HTML")
        self.assertEqual(caught.exception.read(), body)

    def test_text_400_body_readable_after_reraise(self):
        body = _error_body("chat not found")

        def _fake(*args, **kwargs):
            raise _http_error(400, body)

        with mock.patch.object(telegram, "call", side_effect=_fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                telegram.send_text(OWNER, "<b>hi</b>", parse_mode="HTML")
        self.assertEqual(caught.exception.read(), body)

    def test_edit_text_400_body_readable_after_reraise(self):
        body = _error_body("message to edit not found")

        def _fake(*args, **kwargs):
            raise _http_error(400, body)

        with mock.patch.object(telegram, "call", side_effect=_fake):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                telegram.edit_text(OWNER, 5, "hello")
        self.assertEqual(caught.exception.read(), body)

    def test_http_retry_after_restores_body(self):
        raw = json.dumps({
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 7},
        }).encode()
        exc = _http_error(429, raw)
        self.assertEqual(telegram.http_retry_after(exc), 7)
        # The poller logs the same error afterwards: its body
        # must still be readable.
        self.assertEqual(exc.read(), raw)

    def test_http_retry_after_restores_all_readers(self):
        # Round-5 follow-up: the first restore rebound
        # read() only — readlines() and list(exc) still read
        # the drained original (an HTTPError is a
        # _TemporaryFileWrapper whose readlines/iteration
        # delegate to its `file`, not `fp`), and readinto()
        # was never rebound because BytesIO has no `peek`
        # and one try/except hid the AttributeError. Each
        # reader gets a FRESH error: reading consumes the
        # stream, so one error cannot prove all of them.
        raw = json.dumps({
            "ok": False, "error_code": 429,
            "parameters": {"retry_after": 7},
        }).encode()
        readers = (lambda exc: exc.read(),
                   lambda exc: exc.readline(),
                   lambda exc: exc.readlines(),
                   lambda exc: list(exc))
        for read in readers:
            exc = _http_error(429, raw)
            self.assertEqual(telegram.http_retry_after(exc), 7)
            data = read(exc)
            if isinstance(data, (bytes, str)):
                data = [data]
            self.assertEqual(b"".join(data), raw)
        exc = _http_error(429, raw)
        self.assertEqual(telegram.http_retry_after(exc), 7)
        buf = bytearray(len(raw))
        self.assertEqual(exc.readinto(buf), len(raw))
        self.assertEqual(bytes(buf), raw)


class TestRetryStopMarker(AlbumCase):
    """S-4: a /stop landing between the first attempt and the
    retry suppresses the retry."""

    def _stop_after_first(self, attempts):
        # Called from the first transport attempt: record the
        # stop, so the retry (if any) must see it.
        bc.write_stop_marker(
            self.runtime, "current", OWNER, 99, [f"{OWNER}:10"])

    def test_album_caption_retry_suppressed_after_stop(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            if len(attempts) == 1:
                self._stop_after_first(attempts)
                raise _http_error(
                    400, _error_body("can't parse entities"))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}) as send_text:
            result = telegram.send_album(
                OWNER, [p1, p2], caption="<b>bold</b> caption",
                parse_mode="HTML", reply_to=10)
        self.assertEqual(len(attempts), 1,
                         "the retry must never fire after /stop")
        self.assertEqual(result["result"], {"stopped": True})
        self.assertEqual(send_text.call_count, 1)

    def test_album_dimensions_retry_suppressed_after_stop(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            if len(attempts) == 1:
                self._stop_after_first(attempts)
                raise _http_error(
                    400, _error_body("PHOTO_INVALID_DIMENSIONS"))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}):
            result = telegram.send_album(
                OWNER, [p1, p2], caption="<b>bold</b> caption",
                parse_mode="HTML", reply_to=10)
        self.assertEqual(len(attempts), 1,
                         "the retry must never fire after /stop")
        self.assertEqual(result["result"], {"stopped": True})

    def test_photo_retry_suppressed_after_stop(self):
        p = self._write("a.png", PNG)
        attempts = []

        def _fake(*args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                self._stop_after_first(attempts)
                raise _http_error(
                    400, _error_body("can't parse entities"))
            return {"ok": True, "result": {"message_id": 7}}

        with mock.patch.object(
                telegram, "call_multipart", side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}):
            result = telegram.send_photo(
                OWNER, p, caption="<b>x</b>", parse_mode="HTML",
                reply_to=10)
        self.assertEqual(len(attempts), 1,
                         "the retry must never fire after /stop")
        self.assertEqual(result["result"], {"stopped": True})

    def test_document_retry_suppressed_after_stop_keeps_file(self):
        p = self._write("a.bin", b"doc-bytes")
        attempts = []

        def _fake(*args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                self._stop_after_first(attempts)
                raise _http_error(
                    400, _error_body("can't parse entities"))
            return {"ok": True, "result": {"message_id": 7}}

        with mock.patch.object(
                telegram, "call_multipart", side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}):
            result = telegram.send_document(
                OWNER, p, caption="<b>x</b>", parse_mode="HTML",
                reply_to=10)
        self.assertEqual(len(attempts), 1,
                         "the retry must never fire after /stop")
        self.assertEqual(result["result"], {"stopped": True})
        # The outbox file was never sent: the post-send cleanup
        # must not delete it on a stopped turn.
        self.assertTrue(os.path.exists(p))


class TestLateReplyToGroupStop(AlbumCase):
    """S-1: a send threaded to a late album item is suppressed
    by the stopped media group, even though the item's own key
    was never recorded."""

    def _write_inbox(self, message_id, group):
        with open(os.path.join(self.runtime, "inbox.jsonl"),
                  "w") as f:
            f.write(json.dumps(_photo(1, message_id, group, "f1"))
                    + "\n")

    def test_album_threaded_to_late_item_is_suppressed(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        self._write_inbox(222, "g1")
        # The stop recorded the primary (10) and its group —
        # the late item 222 arrived after the stop, so its own
        # key was never recorded.
        bc.write_stop_marker(
            self.runtime, "current", OWNER, 99, [f"{OWNER}:10"],
            media_group_ids=["g1"])
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}):
            result = telegram.send_album(OWNER, [p1, p2], reply_to=222)
        self.assertEqual(attempts, [],
                         "a send threaded to a stopped group "
                         "must never reach the transport")
        self.assertEqual(result["result"], {"stopped": True})

    def test_album_threaded_to_other_group_is_sent(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        self._write_inbox(222, "g1")
        bc.write_stop_marker(
            self.runtime, "current", OWNER, 99, [f"{OWNER}:10"],
            media_group_ids=["other"])
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake), \
                mock.patch.object(
                    telegram, "send_text",
                    return_value={"ok": True}):
            result = telegram.send_album(OWNER, [p1, p2], reply_to=222)
        self.assertEqual(len(attempts), 1)
        self.assertTrue(result.get("ok"))

    def test_reply_stopped_group_awareness(self):
        self._write_inbox(222, "g1")
        bc.write_stop_marker(
            self.runtime, "current", OWNER, 99, [f"{OWNER}:10"],
            media_group_ids=["g1"])
        # The recorded key stops by key; the late item stops
        # by group; an unrelated message stops by neither.
        self.assertTrue(telegram._reply_stopped(OWNER, 10))
        self.assertTrue(telegram._reply_stopped(OWNER, 222))
        self.assertFalse(telegram._reply_stopped(OWNER, 333))


class TestStreamedMultipartBody(AlbumCase):
    """S-6: the multipart body streams from a spooled temp
    file instead of accumulating in RAM."""

    def _capture_request(self, invoke):
        captured = {}

        def _open(request, timeout=0):
            data = request.data
            raw = data.read() if hasattr(data, "read") \
                else bytes(data)
            captured["bytes"] = raw
            captured["length"] = request.get_header("Content-length")
            captured["is_file"] = hasattr(data, "read") \
                and not isinstance(data, (bytes, bytearray))
            underlying = getattr(data, "_file", None)
            captured["spilled"] = underlying is not None \
                and not isinstance(underlying, io.BytesIO)
            captured["in_memory"] = isinstance(
                underlying, io.BytesIO)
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
            invoke()
        return captured

    def test_single_body_streams_bytes_exactly_once(self):
        data = (b"abcdefgh" * 400000)  # ~3.2 MB > one chunk
        doc = self._write("big.bin", data)
        captured = self._capture_request(
            lambda: telegram.call_multipart(
                "sendDocument", {"chat_id": OWNER}, "document", doc))
        body = captured["bytes"]
        self.assertTrue(
            captured["is_file"],
            "the body must be a file-like stream, not bytes")
        self.assertEqual(body.count(data), 1)
        self.assertIn(b"big.bin", body)
        self.assertEqual(int(captured["length"]), len(body))

    def test_large_body_spills_to_disk(self):
        data = (b"abcdefgh" * 400000)  # ~3.2 MB > 1 MiB spool
        doc = self._write("big.bin", data)
        captured = self._capture_request(
            lambda: telegram.call_multipart(
                "sendDocument", {"chat_id": OWNER}, "document", doc))
        self.assertTrue(
            captured["spilled"],
            "a body over the 1 MiB spool threshold must spill "
            "to disk instead of staying in RAM")

    def test_small_body_stays_in_memory(self):
        doc = self._write("a.bin", b"doc-bytes")
        captured = self._capture_request(
            lambda: telegram.call_multipart(
                "sendDocument", {"chat_id": OWNER}, "document", doc))
        self.assertTrue(
            captured["in_memory"],
            "a small body must stay in the memory spool, not "
            "touch disk")

    def test_album_body_streams_with_content_length(self):
        doc = self._write("a.bin", b"doc-bytes")
        pic = self._write("b.png", PNG)
        captured = self._capture_request(
            lambda: telegram.send_album(OWNER, [doc, pic]))
        body = captured["bytes"]
        self.assertTrue(
            captured["is_file"],
            "the album body must be a file-like stream, not bytes")
        self.assertIn(b"doc-bytes", body)
        self.assertIn(b"b.png", body)
        self.assertEqual(int(captured["length"]), len(body))


class TestMultipartSpoolFollowup(AlbumCase):
    """Round-5 follow-up: the multipart body leaked when its
    file vanished mid-build, and the spool lived on tmpfs."""

    def test_body_closed_when_file_vanishes_mid_build(self):
        # The body used to be built BEFORE the try/finally,
        # so a file vanishing between validation and the
        # chunked read leaked the scratch file. Force the
        # failure and assert the body is still closed.
        closed = []

        class TrackingBody(telegram._MultipartBody):
            def close(self):
                closed.append(True)
                super().close()

        doc = self._write("a.bin", b"doc-bytes")
        with mock.patch.object(telegram, "_MultipartBody",
                               TrackingBody), \
                mock.patch.object(telegram, "_append_file_bytes",
                                  side_effect=FileNotFoundError("gone")):
            # _redacted_error turns the FileNotFoundError
            # into a RuntimeError (only HTTPError is kept);
            # on the old code the raw FileNotFoundError
            # escapes instead — either way the body must
            # have been closed, which is what is asserted.
            with self.assertRaises((RuntimeError, FileNotFoundError)):
                telegram.call_multipart(
                    "sendDocument", {"chat_id": OWNER},
                    "document", doc)
        self.assertEqual(closed, [True])

    def test_media_body_closed_when_file_vanishes_mid_build(self):
        closed = []

        class TrackingBody(telegram._MultipartBody):
            def close(self):
                closed.append(True)
                super().close()

        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        items = [{"field": "file0", "path": p1, "kind": "photo"},
                 {"field": "file1", "path": p2, "kind": "photo"}]
        with mock.patch.object(telegram, "_MultipartBody",
                               TrackingBody), \
                mock.patch.object(telegram, "_append_file_bytes",
                                  side_effect=FileNotFoundError("gone")):
            with self.assertRaises((RuntimeError, FileNotFoundError)):
                telegram.call_multipart_media(
                    "sendMediaGroup",
                    {"chat_id": OWNER, "media": "[]"}, items)
        self.assertEqual(closed, [True])

    def test_spool_dir_is_disk_backed(self):
        # /tmp is tmpfs on this VM, so a spilled body there
        # is RAM — the spool must live under the disk-backed
        # runtime dir. SpooledTemporaryFile unlinks its file
        # at creation, so the spill is invisible in listdir:
        # prove the backing filesystem instead, via the
        # spilled fd's st_dev. The probe runtime sits under
        # the repo (disk), not /tmp; where the two devices
        # are the same the not-on-tmpfs check is skipped.
        probe = tempfile.mkdtemp(dir=REPO)
        try:
            runtime = os.path.join(probe, "runtime")
            with mock.patch.dict(os.environ,
                                 {"BRIDGE_DIR": runtime}):
                spool = telegram._multipart_spool_dir()
                self.assertTrue(spool.startswith(runtime))
                body = telegram._MultipartBody()
                try:
                    body.write(
                        b"x" * (2 * telegram._MULTIPART_CHUNK_BYTES))
                    self.assertTrue(body._file._rolled)
                    dev = os.fstat(body._file._file.fileno()).st_dev
                    self.assertEqual(dev, os.stat(spool).st_dev)
                    tmp_dev = os.stat(tempfile.gettempdir()).st_dev
                    if os.stat(spool).st_dev != tmp_dev:
                        self.assertNotEqual(dev, tmp_dev)
                finally:
                    body.close()
        finally:
            shutil.rmtree(probe, ignore_errors=True)

    def test_multipart_body_passes_spool_dir(self):
        # Deterministic version of the disk-backed check
        # above: the st_dev proof cannot discriminate where
        # the spool and the system temp dir share a device
        # (as in a mutation-check copy under /tmp), so this
        # test records the dir the spool is actually created
        # with instead.
        seen = {}
        real = tempfile.SpooledTemporaryFile

        def recording(*args, **kwargs):
            seen.update(kwargs)
            return real(*args, **kwargs)

        with mock.patch.object(telegram.tempfile,
                               "SpooledTemporaryFile", recording):
            body = telegram._MultipartBody()
            try:
                body.write(
                    b"x" * (2 * telegram._MULTIPART_CHUNK_BYTES))
            finally:
                body.close()
        self.assertEqual(seen.get("dir"),
                         telegram._multipart_spool_dir())

    def test_spool_dir_removes_only_stale_files(self):
        import time
        spool = telegram._multipart_spool_dir()
        stale = os.path.join(spool, "stale.tmp")
        fresh = os.path.join(spool, "fresh.tmp")
        for path in (stale, fresh):
            with open(path, "w") as f:
                f.write("x")
        old = time.time() - 2 * 3600
        os.utime(stale, (old, old))
        telegram._multipart_spool_dir()
        self.assertFalse(os.path.exists(stale))
        self.assertTrue(os.path.exists(fresh))
        os.unlink(fresh)


class TestCapWordingRound5(unittest.TestCase):
    """S-7: the cap comment names the per-group cap (the
    round-4 wording test was case-sensitive and missed the
    capital-A 'Aggregate cap' comment)."""

    def test_cap_comment_names_per_group(self):
        with open(os.path.join(REPO, "bin", "telegram.py"),
                  encoding="utf-8") as f:
            text = f.read()
        self.assertNotIn("aggregate", text.lower())
        self.assertIn("# Per-group cap for one media group", text)


if __name__ == "__main__":
    unittest.main()
