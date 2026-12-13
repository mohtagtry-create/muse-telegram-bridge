"""Regression tests for the round-3 Claude review of the
albums batch (BL-1, BL-2, items 1-9).

BL-1: the split-then-album flow broke above 100 MB — the
per-group cap refused the group while split produced 50 MB
parts and send_album_groups grouped by count only. Grouping
is now by count AND bytes, and the default split part size
packs into valid groups; end-to-end tests assert what the
worker actually sends.
BL-2: cross-scan album attach silently lost items — (a) a
redelivered primary's recorded items were rebuilt away when
a sibling joined in the same scan, and (b) a late sibling
attached to a primary the worker was already processing
never reached the worker. The scan now merges into the
primary's existing lists and emits an album-update wake for
late attaches.
Item 1: a late sibling of a STOPPED album is never woken —
the stop marker records media_group_ids and the scan skips
the whole group.
Item 2/3/4: the stop-notice claim / claim-lost / release
paths in edit_rich, the helper and the poller have direct
tests; delete_message inside edit_rich is best-effort; a
failed claim is never "released" (it was never ours).
Item 5: an album stop is claimed as ONE group on both sides,
so a stopped album gets exactly one notice.
Item 6: the sent-message registry appends under a lock and
trims atomically. Item 7: multipart bodies are not copied.
Item 8: attach://fileN maps to the part it names; a
PHOTO_INVALID_DIMENSIONS rejection retries the group as
documents. Item 9: _run_loop's docstring is back in place.
Network calls are mocked."""
import ast
import io
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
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
MB = 1024 * 1024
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

    def _sparse(self, name, size):
        path = os.path.join(self.send_dir, name)
        with open(path, "wb") as f:
            f.truncate(size)
        return path

    def _mock_media(self, ok=True):
        # Snapshot (path, size) at call time: document items
        # are deleted from the outbox after a successful send,
        # so measuring them afterwards would fail.
        calls = []

        def _fake(method, fields, items, timeout=120):
            calls.append((method, fields, [
                (i["path"], os.path.getsize(i["path"]))
                for i in items]))
            return {"ok": ok, "result": [{"message_id": 1}]}, \
                [os.path.realpath(i["path"]) for i in items]
        return mock.patch.object(
            telegram, "call_multipart_media", side_effect=_fake), calls


class TestSplitThenAlbumEndToEnd(AlbumCase):
    """BL-1 + item 8: split a >100 MB file and send the parts;
    assert exactly what goes on the wire, group by group."""

    def test_150mb_split_flow_sends_every_part_in_valid_groups(self):
        src = self._sparse("big.bin", 150 * MB)
        parts = telegram.split_outbox_file(src)
        self.assertGreaterEqual(len(parts), 3)
        # The default part size must pack: no part may be so
        # large that valid groups become impossible.
        for part in parts:
            self.assertLessEqual(
                os.path.getsize(part),
                telegram.ALBUM_MAX_TOTAL_BYTES // 3 + MB)
        patcher, calls = self._mock_media()
        with patcher:
            results = telegram.send_album_groups(OWNER, parts)
        self.assertTrue(all(r.get("ok") for r in results))
        sent_paths = []
        for _method, fields, items in calls:
            self.assertGreaterEqual(len(items), 2)
            self.assertLessEqual(len(items),
                                 telegram.ALBUM_MAX_ITEMS)
            total = sum(size for _p, size in items)
            self.assertLessEqual(total,
                                 telegram.ALBUM_MAX_TOTAL_BYTES)
            media = json.loads(fields["media"])
            # Item 8: attach://fileN names items[N] — the media
            # entries and the uploaded files line up, in order.
            self.assertEqual(
                [e["media"] for e in media],
                ["attach://file%d" % n for n in range(len(items))])
            sent_paths.extend(p for p, _s in items)
        # Every part sent exactly once, in split order.
        self.assertEqual(
            [os.path.realpath(p) for p in sent_paths],
            [os.path.realpath(p) for p in parts])

    def test_600mb_worth_of_parts_all_send(self):
        # Sparse stand-ins for a 600 MB split (19 x 32 MB parts
        # plus a tail): grouping must satisfy count AND bytes.
        parts = [self._sparse("huge.part%d" % n, 32 * MB)
                 for n in range(1, 19)]
        parts.append(self._sparse("huge.part19", 24 * MB))
        patcher, calls = self._mock_media()
        with patcher:
            results = telegram.send_album_groups(OWNER, parts)
        self.assertTrue(all(r.get("ok") for r in results))
        sent = []
        for _m, fields, items in calls:
            self.assertTrue(2 <= len(items)
                            <= telegram.ALBUM_MAX_ITEMS)
            self.assertLessEqual(
                sum(size for _p, size in items),
                telegram.ALBUM_MAX_TOTAL_BYTES)
            media = json.loads(fields["media"])
            self.assertEqual(
                [e["media"] for e in media],
                ["attach://file%d" % n for n in range(len(items))])
            sent.extend(p for p, _s in items)
        # Strict equality, not just a count (round-4 review
        # S-2): every part exactly once, in split order.
        self.assertEqual(
            [os.path.realpath(p) for p in sent],
            [os.path.realpath(p) for p in parts])

    def test_unpackable_sizes_refused_with_clear_error(self):
        # Three 50 MB files can never form valid groups (pairs
        # fit the byte cap but leave a singleton; a triple
        # breaks it): refuse clearly, send nothing.
        paths = [self._sparse("x%d.bin" % n, 50 * MB)
                 for n in range(3)]
        patcher, calls = self._mock_media()
        with patcher:
            with self.assertRaises(ValueError):
                telegram.send_album_groups(OWNER, paths)
        self.assertEqual(calls, [])

    def test_caption_only_on_first_item_of_first_group(self):
        parts = [self._sparse("c%d.bin" % n, 32 * MB)
                 for n in range(5)]
        patcher, calls = self._mock_media()
        with patcher:
            telegram.send_album_groups(
                OWNER, parts, caption="the parts")
        self.assertGreaterEqual(len(calls), 2)
        for index, (_m, fields, _i) in enumerate(calls):
            media = json.loads(fields["media"])
            if index == 0:
                self.assertEqual(media[0].get("caption"),
                                 "the parts")
            else:
                self.assertNotIn("caption", media[0])


class TestPhotoInvalidDimensionsRetry(AlbumCase):
    """Item 8: a PHOTO_INVALID_DIMENSIONS rejection must not
    fail the whole album — the group retries as documents."""

    def test_photo_invalid_dimensions_retries_as_documents(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        body = json.dumps({
            "ok": False, "error_code": 400,
            "description": "Bad Request: PHOTO_INVALID_DIMENSIONS",
        }).encode()
        attempts = []

        def _fake(method, fields, items, timeout=120):
            attempts.append((fields, items))
            if len(attempts) == 1:
                raise urllib.error.HTTPError(
                    "https://api.telegram.org/x", 400,
                    "Bad Request", {}, io.BytesIO(body))
            return {"ok": True, "result": [{"message_id": 7}]}, \
                [os.path.realpath(i["path"]) for i in items]

        with mock.patch.object(
                telegram, "call_multipart_media",
                side_effect=_fake):
            result = telegram.send_album(OWNER, [p1, p2])
        self.assertTrue(result.get("ok"))
        self.assertEqual(len(attempts), 2)
        media = json.loads(attempts[1][0]["media"])
        self.assertEqual([e["type"] for e in media],
                         ["document", "document"])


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


def _text(update_id, message_id, text):
    return {"update_id": update_id, "message": {
        "message_id": message_id, "date": int(time.time()),
        "from": {"id": OWNER, "is_bot": False},
        "chat": {"id": OWNER, "type": "private"}, "text": text}}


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

    def _pending(self):
        with open(os.path.join(self.runtime, "pending.json")) as f:
            return json.load(f)["entries"]

    def _age_primary(self, uid="1", seconds=10000):
        path = os.path.join(self.runtime, "pending.json")
        with open(path) as f:
            data = json.load(f)
        entry = data["entries"][uid]
        entry["woken_at"] = time.time() - seconds
        entry["attempts"] = 1
        with open(path, "w") as f:
            json.dump(data, f)


class TestAlbumAttachKeepsItems(ScanCase):
    """BL-2: what the WORKER receives, in both reproductions."""

    def test_redelivery_plus_late_sibling_keeps_all_items(self):
        # (a) f1..f3 wake as one album; the primary comes back
        # for redelivery in the same scan where f4 arrives.
        self._append(_photo(1, 10, "g1", "f1"),
                     _photo(2, 11, "g1", "f2"),
                     _photo(3, 12, "g1", "f3"))
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        self._age_primary("1")
        self._append(_photo(4, 13, "g1", "f4"))
        payload, _w = self._scan()
        album_wakes = [m for m in payload["new_messages"]
                       if m.get("media_group_id") == "g1"]
        self.assertEqual(len(album_wakes), 1)
        wake = album_wakes[0]
        self.assertEqual(
            [i["message_id"] for i in wake["media_group_items"]],
            [10, 11, 12, 13])
        self.assertEqual(
            wake["media_group_keys"],
            [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12",
             f"{OWNER}:13"])
        # The stored primary carries the full group too, so a
        # further redelivery cannot lose f4 again.
        stored = self._pending()["1"]["payload"]
        self.assertEqual(
            [i["message_id"] for i in stored["media_group_items"]],
            [10, 11, 12, 13])

    def test_late_sibling_reaches_worker_via_update_wake(self):
        # (b) f1+f2 wake; f3 arrives while the worker is busy
        # with the primary — it must be DELIVERED, not silently
        # attached and dropped with the primary's handling.
        self._append(_photo(1, 10, "g1", "f1"),
                     _photo(2, 11, "g1", "f2"))
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        self._append(_photo(3, 12, "g1", "f3"))
        payload, _w = self._scan()
        updates = [m for m in payload["new_messages"]
                   if m.get("media_group_update")]
        self.assertEqual(len(updates), 1)
        update = updates[0]
        self.assertEqual(
            [i["message_id"]
             for i in update["media_group_new_items"]], [12])
        self.assertEqual(
            [i["message_id"] for i in update["media_group_items"]],
            [10, 11, 12])
        self.assertEqual(
            update["media_group_keys"],
            [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12"])
        # Handling the primary still clears every sibling.
        with open(self.handled, "a") as f:
            f.write(f"{OWNER}:10\n")
        payload, _w = self._scan()
        self.assertEqual(payload["pending"], 0)


class TestStoppedAlbumLateSibling(ScanCase):
    """Item 1: the stop marker records the media group; a late
    sibling of a stopped album is never woken."""

    def test_stop_records_group_and_scan_skips_late_sibling(self):
        for upd in (_photo(1, 10, "g1", "f1"),
                    _photo(2, 11, "g1", "f2"),
                    _photo(3, 12, "g1", "f3"),
                    _text(4, 13, "/stop")):
            self._append(upd)
        with open(os.path.join(self.runtime,
                               "placeholders.json"), "w") as f:
            json.dump({f"{OWNER}:12": {"draft_id": 12}}, f)
        open(self.handled, "w").close()
        _kind, payload = bc.classify(_text(4, 13, "/stop"), OWNER)
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER, payload)
        self.assertEqual(len(stopped), 3)
        marker = bc.load_stop_marker(self.runtime)
        self.assertIn("g1", bc.stopped_media_group_ids(marker))
        # A sibling that only arrives AFTER the stop: the scan
        # must not wake it and must not park it in pending.
        self._append(_photo(5, 14, "g1", "f4"))
        payload, _w = self._scan()
        self.assertEqual(payload["new_messages"], [])
        self.assertNotIn("5", self._pending())


class NoticeCase(AlbumCase):
    """Items 2-5: claim discipline across helper and poller."""

    def _stop_marker(self, keys, notice=()):
        bc.write_stop_marker(self.runtime, "current", OWNER, 99,
                             list(keys))
        if notice:
            bc.claim_stop_notice(self.runtime, list(notice))

    def _placeholders(self, mapping):
        with open(os.path.join(self.runtime,
                               "placeholders.json"), "w") as f:
            json.dump(mapping, f)


class TestEditRichClaimPaths(NoticeCase):
    KEY = f"{OWNER}:10"

    def setUp(self):
        super().setUp()
        self._stop_marker([self.KEY])
        self._placeholders({self.KEY: {"placeholder_message_id": 55}})

    def test_claim_won_placeholder_becomes_the_notice(self):
        with mock.patch.object(telegram, "edit_text") as edit, \
                mock.patch.object(telegram, "delete_message") as dele:
            edit.return_value = {"ok": True, "result": True}
            result = telegram.edit_rich(OWNER, 55, "the answer")
        edit.assert_called_once()
        self.assertEqual(edit.call_args[0][2], telegram.stop_notice())
        dele.assert_not_called()
        self.assertTrue(result.get("ok"))

    def test_claim_lost_deletes_placeholder_and_sends_nothing(self):
        bc.claim_stop_notice(self.runtime, [self.KEY])
        with mock.patch.object(telegram, "edit_text") as edit, \
                mock.patch.object(telegram, "delete_message") as dele:
            dele.return_value = {"ok": True, "result": True}
            result = telegram.edit_rich(OWNER, 55, "the answer")
        edit.assert_not_called()
        dele.assert_called_once_with(OWNER, 55)
        self.assertEqual(result["result"], {"stopped": True})

    def test_claim_lost_delete_failure_is_best_effort(self):
        # Item 3: the placeholder may be undeletable (already
        # gone, older than 48h) — edit_rich must not raise.
        bc.claim_stop_notice(self.runtime, [self.KEY])
        with mock.patch.object(
                telegram, "delete_message",
                side_effect=RuntimeError("message too old")):
            result = telegram.edit_rich(OWNER, 55, "the answer")
        self.assertEqual(result["result"], {"stopped": True})

    def test_failed_edit_releases_claim_and_falls_back(self):
        with mock.patch.object(
                telegram, "edit_text",
                side_effect=RuntimeError("edit failed")), \
                mock.patch.object(
                    telegram, "_send_stop_notice",
                    return_value=True) as notice:
            telegram.edit_rich(OWNER, 55, "the answer")
        notice.assert_called_once()
        # The claim was released, so the key is claimable again.
        self.assertEqual(
            bc.claim_stop_notice(self.runtime, [self.KEY]),
            [self.KEY])

    def test_failed_claim_is_never_released(self):
        # Item 4: claim itself raises (the marker was claimed
        # by the OTHER sender first) — a later release must not
        # free a claim this side never took.
        bc.claim_stop_notice(self.runtime, [self.KEY])
        with mock.patch.object(
                bc, "claim_stop_notice",
                side_effect=RuntimeError("lock error")), \
                mock.patch.object(
                    telegram, "edit_text",
                    side_effect=RuntimeError("edit failed")), \
                mock.patch.object(
                    telegram, "_send_stop_notice",
                    return_value=True):
            telegram.edit_rich(OWNER, 55, "the answer")
        self.assertTrue(bc.stop_notice_sent(self.runtime, self.KEY))


class TestNoticeReleaseOnFailure(NoticeCase):
    KEY = f"{OWNER}:10"

    def setUp(self):
        super().setUp()
        self._stop_marker([self.KEY])

    def test_helper_failed_send_releases_its_claim(self):
        with mock.patch.object(
                telegram, "send_text",
                side_effect=RuntimeError("api down")):
            sent = telegram._send_stop_notice(OWNER, reply_to=10)
        self.assertFalse(sent)
        self.assertEqual(
            bc.claim_stop_notice(self.runtime, [self.KEY]),
            [self.KEY])

    def test_helper_failed_claim_is_never_released(self):
        bc.claim_stop_notice(self.runtime, [self.KEY])
        with mock.patch.object(
                bc, "claim_stop_notice",
                side_effect=RuntimeError("lock error")), \
                mock.patch.object(
                    telegram, "send_text",
                    side_effect=RuntimeError("api down")):
            telegram._send_stop_notice(OWNER, reply_to=10)
        self.assertTrue(bc.stop_notice_sent(self.runtime, self.KEY))

    def test_poller_failed_send_releases_its_claim(self):
        with mock.patch.object(
                poller, "_send_control_reply", return_value=False):
            poller._send_stop_notice(
                OWNER, 99, None, runtime_dir=self.runtime,
                stopped=[self.KEY])
        self.assertEqual(
            bc.claim_stop_notice(self.runtime, [self.KEY]),
            [self.KEY])

    def test_poller_failed_claim_is_never_released(self):
        bc.claim_stop_notice(self.runtime, [self.KEY])
        with mock.patch.object(
                bc, "claim_stop_notice",
                side_effect=RuntimeError("lock error")), \
                mock.patch.object(
                    poller, "_send_control_reply",
                    return_value=False):
            poller._send_stop_notice(
                OWNER, 99, None, runtime_dir=self.runtime,
                stopped=[self.KEY])
        self.assertTrue(bc.stop_notice_sent(self.runtime, self.KEY))


class TestAlbumStopOneNotice(NoticeCase):
    """Item 5: whichever side notices first claims the WHOLE
    album group; the other side then sends nothing."""

    KEYS = [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12"]

    def setUp(self):
        super().setUp()
        self._stop_marker(self.KEYS)
        with open(os.path.join(self.runtime, "inbox.jsonl"),
                  "w") as f:
            for upd in (_photo(1, 10, "g1", "f1"),
                        _photo(2, 11, "g1", "f2"),
                        _photo(3, 12, "g1", "f3")):
                f.write(json.dumps(upd) + "\n")

    def test_helper_first_then_poller_sends_nothing_more(self):
        sends = []
        with mock.patch.object(
                telegram, "send_text",
                side_effect=lambda *a, **k: sends.append(a)), \
                mock.patch.object(
                    poller, "_send_control_reply",
                    return_value=True) as control:
            self.assertTrue(
                telegram._send_stop_notice(OWNER, reply_to=10))
            poller._send_stop_notice(
                OWNER, 99, None, runtime_dir=self.runtime,
                stopped=self.KEYS)
        self.assertEqual(len(sends), 1)
        control.assert_not_called()

    def test_poller_first_then_helper_sends_nothing_more(self):
        sends = []
        with mock.patch.object(
                telegram, "send_text",
                side_effect=lambda *a, **k: sends.append(a)), \
                mock.patch.object(
                    poller, "_send_control_reply",
                    return_value=True) as control:
            poller._send_stop_notice(
                OWNER, 99, None, runtime_dir=self.runtime,
                stopped=self.KEYS)
            self.assertFalse(
                telegram._send_stop_notice(OWNER, reply_to=11))
        self.assertEqual(len(sends), 0)
        self.assertEqual(control.call_count, 1)


class TestSentRegistryLock(AlbumCase):
    """Item 6: registry appends hold the registry lock, and
    the trim leaves a valid, bounded file."""

    def test_append_blocks_on_registry_lock(self):
        import fcntl
        path = telegram._sent_messages_path()
        lock_file = open(path + ".lock", "a", encoding="utf-8")
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        done = []

        def _record():
            telegram._record_sent_messages(
                OWNER, {"ok": True, "result": {"message_id": 42}})
            done.append(True)

        worker = threading.Thread(target=_record)
        try:
            worker.start()
            worker.join(timeout=0.5)
            self.assertFalse(
                done, "append went through while the registry "
                      "lock was held")
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)
            lock_file.close()
        worker.join(timeout=10)
        self.assertEqual(done, [True])
        self.assertTrue(
            telegram.sent_message_registered(OWNER, 42))

    def test_trim_keeps_file_valid_and_bounded(self):
        path = telegram._sent_messages_path()
        with open(path, "w", encoding="utf-8") as f:
            for mid in range(9000):
                f.write(json.dumps(
                    {"chat_id": OWNER, "message_id": mid}) + "\n")
        telegram._record_sent_messages(
            OWNER, {"ok": True, "result": {"message_id": 424242}})
        with open(path, encoding="utf-8") as f:
            lines = [ln for ln in f if ln.strip()]
        self.assertLessEqual(len(lines),
                             telegram.SENT_MESSAGES_MAX)
        for line in lines:
            json.loads(line)
        self.assertTrue(
            telegram.sent_message_registered(OWNER, 424242))


class TestMultipartBodyNotCopied(AlbumCase):
    """Item 7 (round-5 review): the request carries a spooled
    stream, not a bytes() copy of a bytearray body. The mock
    reads the stream inside the transport call — the stream is
    closed once the request returns."""

    def _capture_body(self, invoke):
        captured = {}

        def _open(request, timeout=0):
            data = request.data
            captured["bytes"] = data.read() \
                if hasattr(data, "read") else bytes(data)
            captured["length"] = request.get_header("Content-length")
            captured["is_file"] = hasattr(data, "read") \
                and not isinstance(data, (bytes, bytearray))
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

    def test_single_multipart_body_streams_from_file(self):
        doc = self._write("a.bin", b"doc-bytes")
        captured = self._capture_body(
            lambda: telegram.call_multipart(
                "sendDocument", {"chat_id": OWNER}, "document", doc))
        self.assertTrue(captured["is_file"],
                        "the body must be a file-like stream")
        self.assertIn(b"doc-bytes", captured["bytes"])
        self.assertEqual(int(captured["length"]),
                         len(captured["bytes"]))

    def test_media_multipart_body_streams_from_file(self):
        doc = self._write("a.bin", b"doc-bytes")
        pic = self._write("b.png", PNG)
        captured = self._capture_body(
            lambda: telegram.send_album(OWNER, [doc, pic]))
        self.assertTrue(captured["is_file"],
                        "the album body must be a file-like stream")
        self.assertIn(b"doc-bytes", captured["bytes"])
        self.assertEqual(int(captured["length"]),
                         len(captured["bytes"]))


class TestRunLoopDocstring(unittest.TestCase):
    """Item 9: _run_loop's docstring sits at the top of the
    function again, where Python exposes it."""

    def test_run_loop_docstring_in_place(self):
        self.assertIsNotNone(poller._run_loop.__doc__)
        self.assertIn("poll loop", poller._run_loop.__doc__)

    def test_no_stray_docstring_after_guard(self):
        path = os.path.join(HERE, "..", "poller", "poller.py")
        with open(path, encoding="utf-8") as f:
            tree = ast.parse(f.read())
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) \
                    and node.name == "_run_loop":
                self.assertIsInstance(
                    node.body[0], ast.Expr)
                self.assertIsInstance(
                    node.body[0].value, ast.Constant)
                self.assertIsInstance(
                    node.body[0].value.value, str)
                break
        else:
            self.fail("_run_loop not found")


if __name__ == "__main__":
    unittest.main()
