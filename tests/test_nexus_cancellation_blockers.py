"""Exercise canceled Nexus receipts with only disposable Downloads fixtures."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import get_ident
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive
from mo2_codex_bridge.nexus_downloads import NexusDownloads
import test_nexus_downloads as fixtures


class CancellationBlockerTests(TestCase):
    setUp = fixtures.DownloadsFixture.setUp
    open_bridge = fixtures.DownloadsFixture.open_bridge
    start = fixtures.DownloadsFixture.start
    status = fixtures.DownloadsFixture.status
    retry = fixtures.DownloadsFixture.retry
    make_download = fixtures.DownloadsFixture.make_download

    def cancel_first_download(self, *, bridge=None):
        receipt = self.start(mode="premium", bridge=bridge)["download_id"]
        part = self.make_download("first.zip", incomplete=True)
        part.unlink()
        Path(str(part) + ".meta").unlink()
        return receipt

    def request_next_file(self):
        self.native.category = 3
        return self.start(mode="premium", url=fixtures.FILE_URL.replace("file_id=42", "file_id=43"))

    def test_unidentified_import_reports_blocker_then_rechecks_same_canceled_receipt(self):
        receipt = self.cancel_first_download()
        unknown = self.downloads / "Unidentified import.zip"
        payload = b"disposable unrelated local archive"
        unknown.write_bytes(payload)
        self.now += 6

        result = self.status(receipt)
        self.assertEqual((result["status"], result.get("reason")), ("unverified", "download_identity_unverified"))
        self.assertEqual(result["blockers"], [{"name": unknown.name, "reason": "missing_metadata"}])
        self.assertFalse(result["blockers_truncated"])
        self.assertEqual(result["next_read_only_check"], {"action": "nexus_download_status", "params": {"download_id": receipt}})
        self.assertIn("independently verify", result["message"])
        self.assertNotIn(str(self.downloads), json.dumps(result))

        blocked = self.request_next_file()
        self.assertEqual((blocked["status"], blocked["previous_download_id"]), ("waiting_for_previous_download", receipt))
        self.assertEqual(blocked["next_read_only_check"], result["next_read_only_check"])
        self.native.category = 1
        with self.assertRaises(ValueError):
            self.retry(receipt, wait=False)
        self.assertEqual(unknown.read_bytes(), payload)
        self.assertEqual([item[2] for item in self.native.queued], [42])

        moved = unknown.rename(self.root / unknown.name)
        resolved = self.status(receipt)
        self.assertEqual(resolved["status"], "no_archive")
        self.assertTrue(resolved["queue_idle"])
        self.assertNotIn("blockers", resolved)
        self.assertEqual(self.request_next_file()["status"], "tracking_native_request")
        self.assertEqual([item[2] for item in self.native.queued], [42, 43])
        self.assertEqual(moved.read_bytes(), payload)

    def test_existing_unrelated_archive_can_be_classified_by_exact_metadata(self):
        receipt = self.cancel_first_download()
        unknown = self.downloads / "other.zip"
        unknown.write_bytes(b"archive")
        self.assertEqual(self.status(receipt)["status"], "unverified")
        self.make_download(unknown.name, file_id=41)
        self.assertEqual(self.status(receipt)["status"], "no_archive")
        paced = self.request_next_file()
        self.assertEqual((paced["status"], paced["retry_after_seconds"]), ("download_paced", 5))
        self.now += 5
        self.assertEqual(self.request_next_file()["status"], "tracking_native_request")
        self.assertTrue(unknown.is_file())
        self.assertEqual([item[2] for item in self.native.queued], [42, 43])

    def test_expected_numbered_alias_stays_blocked_even_with_other_file_identity(self):
        info = {"size_bytes": 7, "expected_name": "expected.zip", "expires": self.now + 300}
        with patch.object(self.bridge, "_premium_info", return_value=info):
            receipt = self.cancel_first_download()
        unknown = self.make_download("2_expected.zip", file_id=41, incomplete=True)
        result = self.status(receipt)
        self.assertEqual(result["status"], "unverified")
        self.assertIn({"name": unknown.name, "reason": "expected_filename"}, result.get("blockers", []))
        self.assertTrue(all(item.get("name", "").startswith(unknown.name) for item in result["blockers"]))
        self.assertNotIn("private-url-that-must-never-leave-metadata", json.dumps(result))
        self.now += 6
        self.assertEqual(self.request_next_file()["status"], "waiting_for_previous_download")
        self.assertEqual([item[2] for item in self.native.queued], [42])

    def test_new_unknown_file_after_worker_scan_invalidates_old_absence(self):
        receipt = self.cancel_first_download()
        args = {"download_id": receipt}
        self.assertEqual(self.bridge.status(args)["status"], "checking_archive")
        unknown = self.downloads / "appeared-after-scan.zip"
        unknown.write_bytes(b"unidentified")
        result = self.bridge.status(args)
        self.assertEqual(result["status"], "unverified")
        self.assertNotIn("queue_idle", result)
        self.assertEqual(self.status(receipt).get("blockers"), [{"name": unknown.name, "reason": "missing_metadata"}])
        self.now += 6
        self.assertEqual(self.request_next_file()["status"], "waiting_for_previous_download")

    def test_status_checks_disk_off_owner_thread_and_native_idle_on_owner(self):
        engine = NexusDownloads(self.organizer, self.data, native=self.native, catalog=lambda *_: fixtures.CATALOG,
                                executor=ThreadPoolExecutor(max_workers=2), clock=lambda: self.now)
        self.addCleanup(engine.close)
        listing = {"url": fixtures.MOD_URL}
        if engine.files(listing)["status"] == "pending":
            lookup = next(iter(engine.lookups.values()))
            lookup["future"].result(timeout=5)
        self.assertEqual(engine.files(listing)["status"], "available")
        receipt = self.cancel_first_download(bridge=engine)
        owner_thread = get_ident()
        file_calls = []
        queue_calls = []
        original_read = nexus_archive._read_meta
        native_idle = self.native.download_queue_idle
        self.make_download("other.zip", file_id=41)

        def track_file(*args, **kwargs):
            file_calls.append(get_ident())
            return original_read(*args, **kwargs)

        def track_queue(*args, **kwargs):
            queue_calls.append(get_ident())
            return native_idle(*args, **kwargs)

        args = {"download_id": receipt}
        with (patch.object(nexus_archive, "_read_meta", side_effect=track_file),
              patch.object(self.native, "download_queue_idle", side_effect=track_queue)):
            self.assertEqual(engine.status(args)["status"], "checking_archive")
            engine.checks[receipt].result(timeout=5)
            self.assertEqual(engine.status(args)["status"], "no_archive")
        self.assertTrue(file_calls)
        self.assertNotIn(owner_thread, file_calls)
        self.assertTrue(queue_calls)
        self.assertEqual(set(queue_calls), {owner_thread})
