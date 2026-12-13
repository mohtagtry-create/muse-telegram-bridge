"""Regression tests for the round-2 Claude review of the
albums batch (B1-B3, N1-N6).

B1: a mixed photo+document media group is rejected by
Telegram — groups must be homogeneous, and an over-photo-cap
image degrades to a document instead of failing.
B2: stop.json has two writers (poller and helper); every
read-modify-write now runs under an flock, and the stop
notice is claimed atomically before it is sent.
B3: inbound albums — items arriving in a later scan attach
to the pending primary instead of waking alone; /stop on one
album item stops the whole group; the poller signals once
per album, not once per item.
N1: >10 files are sent as BALANCED album groups (6+5, never
10+1). N2: a per-group size cap stops a media group from
being built as a ~1 GB in-memory body. N3: the delete_message
CLI only deletes messages recorded in the bridge's own
sent-message registry. N4: split_file sanity (minimum part
size, stale-part cleanup, part-count cap). N5: caption length
is validated up front. N6: album siblings leave pending when
their primary is dropped, not just when it is handled.
Network calls are mocked."""
import json
import os
import shutil
import sys
import tempfile
import threading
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
            return {"ok": ok, "result": [{"message_id": 1}]}, \
                [os.path.realpath(i["path"]) for i in items]
        return mock.patch.object(
            telegram, "call_multipart_media", side_effect=_fake)


class TestMixedAlbumHomogeneous(AlbumCase):
    """B1: the media JSON that actually goes on the wire."""

    def _wire_media(self, paths, **kw):
        captured = {}

        def _open(request, timeout=0):
            # Round-5 review S-6: the body is a spooled stream
            # closed once the request returns — read it here,
            # while the transport holds it.
            captured["body"] = request.data.read()
            response = mock.MagicMock()
            response.read.side_effect = [
                json.dumps({"ok": True, "result": []}).encode(),
                b""]
            response.__enter__.return_value = response
            response.__exit__.return_value = False
            return response

        opener = mock.MagicMock()
        opener.open.side_effect = _open
        with mock.patch.object(urllib.request, "build_opener",
                               return_value=opener):
            telegram.send_album(OWNER, paths, **kw)
        body = captured["body"]
        start = body.index(b'name="media"')
        start = body.index(b"\r\n\r\n", start) + 4
        end = body.index(b"\r\n--", start)
        return json.loads(body[start:end].decode("utf-8"))

    def test_mixed_group_is_all_documents_on_the_wire(self):
        doc = self._write("a.bin", b"doc-bytes")
        pic = self._write("b.png", PNG)
        media = self._wire_media([doc, pic])
        self.assertEqual([e["type"] for e in media],
                         ["document", "document"])

    def test_all_photo_group_stays_photos(self):
        p1 = self._write("a.png", PNG)
        p2 = self._write("b.png", PNG)
        with self._mock_media() as m:
            telegram.send_album(OWNER, [p1, p2])
        media = json.loads(m.call_args[0][1]["media"])
        self.assertEqual([e["type"] for e in media],
                         ["photo", "photo"])

    def test_oversize_photo_degrades_to_document(self):
        big = self._write("big.png", PNG + b"\x00" * 64)
        small = self._write("small.png", PNG)
        with mock.patch.object(bc, "MAX_PHOTO_BYTES", 40), \
                self._mock_media() as m:
            telegram.send_album(OWNER, [big, small])
        media = json.loads(m.call_args[0][1]["media"])
        self.assertEqual([e["type"] for e in media],
                         ["document", "document"])

    def test_photo_sent_as_document_is_kept(self):
        # Cleanup follows the file's natural kind: a photo that
        # travelled as a document is still kept, like send_photo.
        doc = self._write("a.bin", b"doc")
        pic = self._write("b.png", PNG)
        with self._mock_media():
            telegram.send_album(OWNER, [doc, pic])
        self.assertFalse(os.path.exists(doc))
        self.assertTrue(os.path.exists(pic))


class TestBalancedGroups(AlbumCase):
    """N1: balanced album grouping for more than 10 files."""

    def test_balanced_chunks_sizes(self):
        self.assertEqual(
            [len(g) for g in bc.balanced_chunks(range(11), 10)],
            [6, 5])
        self.assertEqual(
            [len(g) for g in bc.balanced_chunks(range(21), 10)],
            [7, 7, 7])
        self.assertEqual(
            [len(g) for g in bc.balanced_chunks(range(20), 10)],
            [10, 10])
        self.assertEqual(bc.balanced_chunks([], 10), [])
        flat = [x for g in bc.balanced_chunks(range(11), 10)
                for x in g]
        self.assertEqual(flat, list(range(11)))

    def test_eleven_files_send_as_six_plus_five(self):
        paths = [self._write("f%02d.bin" % i, b"x")
                 for i in range(11)]
        sizes = []
        real_send = telegram.send_album

        def _counting(chat_id, group, **kw):
            sizes.append(len(group))
            return real_send(chat_id, group, **kw)

        with self._mock_media(), mock.patch.object(
                telegram, "send_album", side_effect=_counting):
            results = telegram.send_album_groups(OWNER, paths)
        self.assertEqual(sizes, [6, 5])
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r["ok"] for r in results))


class TestAggregateCap(AlbumCase):
    """N2: the group's total size is capped, with a clear error."""

    def test_per_group_cap_refuses_huge_group(self):
        p1 = self._write("a.bin", b"x" * 64)
        p2 = self._write("b.bin", b"x" * 64)
        with mock.patch.object(telegram, "ALBUM_MAX_TOTAL_BYTES",
                               100):
            with self.assertRaises(ValueError) as ctx:
                telegram.send_album(OWNER, [p1, p2])
        self.assertIn("per-group", str(ctx.exception))


class TestCaptionValidation(AlbumCase):
    """N5: over-long captions fail before any API call."""

    def test_album_caption_over_limit_refused(self):
        p1 = self._write("a.bin", b"x")
        p2 = self._write("b.bin", b"x")
        with self._mock_media() as m:
            with self.assertRaises(ValueError):
                telegram.send_album(OWNER, [p1, p2],
                                    caption="x" * 1025)
        m.assert_not_called()

    def test_html_caption_measured_by_visible_length(self):
        p1 = self._write("a.bin", b"x")
        p2 = self._write("b.bin", b"x")
        caption = "<b>" + "x" * 1000 + "</b>"
        with self._mock_media():
            out = telegram.send_album(OWNER, [p1, p2],
                                      caption=caption,
                                      parse_mode="HTML")
        self.assertTrue(out["ok"])

    def test_photo_caption_over_limit_refused(self):
        pic = self._write("a.png", PNG)
        with self.assertRaises(ValueError):
            telegram.send_photo(OWNER, pic, caption="x" * 2000)


class TestSplitSanity(AlbumCase):
    """N4: split_file sanity guards."""

    def test_part_size_below_minimum_refused(self):
        src = self._write("a.bin", b"x" * 100)
        with self.assertRaises(ValueError) as ctx:
            telegram.split_outbox_file(src, part_bytes=1000)
        self.assertIn("minimum", str(ctx.exception))

    def test_resplit_removes_stale_higher_parts(self):
        data = b"y" * (5 * bc.MIN_PART_BYTES // 2)
        src = self._write("big.bin", data)
        parts = telegram.split_outbox_file(
            src, part_bytes=bc.MIN_PART_BYTES)
        self.assertEqual(len(parts), 3)
        parts = telegram.split_outbox_file(
            src, part_bytes=2 * bc.MIN_PART_BYTES)
        self.assertEqual(len(parts), 2)
        self.assertFalse(os.path.exists(
            os.path.join(self.send_dir, "big.bin.part3")))

    def test_part_count_cap_refused(self):
        src = self._write("big.bin", b"z" * (3 * bc.MIN_PART_BYTES))
        with mock.patch.object(bc, "MAX_SPLIT_PARTS", 2):
            with self.assertRaises(ValueError):
                telegram.split_outbox_file(
                    src, part_bytes=bc.MIN_PART_BYTES)


class TestDeleteConfinement(AlbumCase):
    """N3: the CLI delete path only deletes registered ids."""

    def test_unregistered_message_refused(self):
        with mock.patch.object(telegram, "call") as m:
            with self.assertRaises(ValueError):
                telegram.delete_message(OWNER, 999,
                                        recorded_only=True)
        m.assert_not_called()

    def test_registered_message_deletes(self):
        telegram._record_sent_messages(
            OWNER, {"ok": True, "result": {"message_id": 555}})
        self.assertTrue(
            telegram.sent_message_registered(OWNER, 555))
        self.assertFalse(
            telegram.sent_message_registered(OWNER, 556))
        with mock.patch.object(
                telegram, "call",
                return_value={"ok": True, "result": True}) as m:
            out = telegram.delete_message(OWNER, 555,
                                          recorded_only=True)
        self.assertTrue(out["ok"])
        self.assertEqual(m.call_args[0][0], "deleteMessage")

    def test_media_group_result_registers_every_id(self):
        telegram._record_sent_messages(OWNER, {
            "ok": True,
            "result": [{"message_id": 1}, {"message_id": 2}]})
        self.assertTrue(telegram.sent_message_registered(OWNER, 1))
        self.assertTrue(telegram.sent_message_registered(OWNER, 2))


class TestStopMarkerLocking(unittest.TestCase):
    """B2: marker writes are serialized; claims are atomic."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.runtime = self.tmp.name
        bc.write_stop_marker(self.runtime, "current", OWNER, 12,
                             [f"{OWNER}:10"])

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def test_claim_is_single_winner(self):
        first = bc.claim_stop_notice(self.runtime, [f"{OWNER}:10"])
        second = bc.claim_stop_notice(self.runtime, [f"{OWNER}:10"])
        self.assertEqual(first, [f"{OWNER}:10"])
        self.assertEqual(second, [])

    def test_release_makes_key_claimable_again(self):
        bc.claim_stop_notice(self.runtime, [f"{OWNER}:10"])
        bc.release_stop_notice(self.runtime, [f"{OWNER}:10"])
        self.assertEqual(
            bc.claim_stop_notice(self.runtime, [f"{OWNER}:10"]),
            [f"{OWNER}:10"])

    def test_concurrent_claims_have_exactly_one_winner(self):
        wins = []
        barrier = threading.Barrier(8)

        def _claim():
            barrier.wait(timeout=10)
            if bc.claim_stop_notice(self.runtime, [f"{OWNER}:10"]):
                wins.append(1)

        threads = [threading.Thread(target=_claim)
                   for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15)
        self.assertEqual(len(wins), 1)

    def test_interleaved_writes_lose_nothing(self):
        # Claude's B2 reproduction: the poller records a new
        # stop while the helper records a notice for an older
        # key. Both loads are forced onto the same stale
        # snapshot (a barrier with a timeout: under the lock
        # the second load simply waits and then reads fresh).
        real_load = bc.load_stop_marker
        barrier = threading.Barrier(2)

        def _slow_load(runtime_dir):
            snapshot = real_load(runtime_dir)
            try:
                barrier.wait(timeout=1.0)
            except threading.BrokenBarrierError:
                pass
            return snapshot

        def _poller_write():
            bc.write_stop_marker(self.runtime, "current", OWNER,
                                 20, [f"{OWNER}:11"])

        def _helper_write():
            bc.mark_stop_notice_sent(self.runtime, [f"{OWNER}:10"])

        with mock.patch.object(bc, "load_stop_marker",
                               side_effect=_slow_load):
            t1 = threading.Thread(target=_poller_write)
            t2 = threading.Thread(target=_helper_write)
            t1.start()
            t2.start()
            t1.join(timeout=15)
            t2.join(timeout=15)
        self.assertTrue(bc.is_key_stopped(self.runtime,
                                          f"{OWNER}:11"))
        self.assertTrue(bc.stop_notice_sent(self.runtime,
                                            f"{OWNER}:10"))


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


class TestCrossScanAlbumAttach(ScanCase):
    """B3(i): a late album item attaches to the pending primary."""

    def test_late_sibling_attaches_without_waking(self):
        # Renamed in round 3 (BL-2b): the sibling still
        # attaches to the pending primary, but the worker is
        # NOT left in the dark — the scan emits one album
        # UPDATE wake carrying the new item, because the
        # primary's first wake already went out without it.
        self._append(_photo(1, 10, "g1", "f1"))
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        # The second item arrives in a LATER scan.
        self._append(_photo(2, 11, "g1", "f2"))
        payload, _w = self._scan()
        self.assertEqual(len(payload["new_messages"]), 1)
        update = payload["new_messages"][0]
        self.assertTrue(update.get("media_group_update"))
        self.assertEqual(
            [i["message_id"]
             for i in update["media_group_new_items"]], [11])
        entries = self._pending()
        self.assertEqual(len(entries), 2)
        sibling = entries["2"]
        self.assertEqual(sibling["grouped_into"], 1)
        primary = entries["1"]["payload"]
        self.assertEqual(primary["media_group_count"], 2)
        self.assertEqual(primary["media_group_keys"],
                         [f"{OWNER}:10", f"{OWNER}:11"])
        # Handling the primary clears the sibling too.
        with open(self.handled, "a") as f:
            f.write(f"{OWNER}:10\n")
        payload, _w = self._scan()
        self.assertEqual(payload["pending"], 0)


class TestOrphanSiblings(ScanCase):
    """N6: siblings leave pending when their primary is dropped."""

    def test_sibling_cleared_when_primary_drop_confirmed(self):
        self._append(_photo(1, 10, "g1", "f1"),
                     _photo(2, 11, "g1", "f2"))
        self._scan()
        # The primary is dropped (retry cap / TTL) and the
        # worker confirms the owner was told (drop key handled).
        path = os.path.join(self.runtime, "pending.json")
        with open(path) as f:
            data = json.load(f)
        data["entries"]["1"]["dropped"] = True
        data["entries"]["1"]["drop_reason"] = "retry cap reached"
        with open(path, "w") as f:
            json.dump(data, f)
        with open(self.handled, "a") as f:
            f.write(f"{OWNER}:drop:1\n")
        payload, _w = self._scan()
        self.assertEqual(payload["pending"], 0)


class TestStopOnAlbum(unittest.TestCase):
    """B3(ii): /stop on one album item stops the whole group."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.tmp.name
        self.runtime = d
        self.inbox = os.path.join(d, "inbox.jsonl")
        self.handled = os.path.join(d, "handled.txt")
        with open(self.inbox, "w") as f:
            for upd in (_photo(1, 10, "g1", "f1"),
                        _photo(2, 11, "g1", "f2"),
                        _photo(3, 12, "g1", "f3"),
                        _text(4, 13, "/stop")):
                f.write(json.dumps(upd) + "\n")
        open(self.handled, "w").close()
        # The newest item looks "current": a placeholder exists
        # only for message 12, so a plain /stop targets it.
        with open(os.path.join(d, "placeholders.json"), "w") as f:
            json.dump({f"{OWNER}:12": {"draft_id": 12}}, f)

    def tearDown(self):
        cleanup_tmpdir(self.tmp)

    def test_stop_expands_to_whole_album(self):
        _kind, payload = bc.classify(_text(4, 13, "/stop"), OWNER)
        stopped = poller.handle_stop_command(
            self.runtime, self.inbox, self.handled, OWNER, payload)
        self.assertEqual(
            stopped,
            [f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12"])
        for mid in (10, 11, 12):
            self.assertTrue(
                bc.is_key_stopped(self.runtime, f"{OWNER}:{mid}"))
        with open(self.handled) as f:
            handled = {line.strip() for line in f if line.strip()}
        self.assertTrue(
            {f"{OWNER}:10", f"{OWNER}:11", f"{OWNER}:12",
             f"{OWNER}:13"} <= handled)


class TestAlbumSignalOnce(unittest.TestCase):
    """B3(iii): one signal per (chat, media group)."""

    def test_only_first_item_signals(self):
        seen = set()
        p1 = {"media_group_id": "g1"}
        p2 = {"media_group_id": "g1"}
        other = {"media_group_id": "g2"}
        plain = {"text": "hi"}
        self.assertTrue(poller.album_signal_once(seen, OWNER, p1))
        self.assertFalse(poller.album_signal_once(seen, OWNER, p2))
        self.assertTrue(poller.album_signal_once(seen, OWNER, other))
        self.assertTrue(poller.album_signal_once(seen, OWNER, plain))
        self.assertTrue(poller.album_signal_once(seen, OWNER, plain))


if __name__ == "__main__":
    unittest.main()
