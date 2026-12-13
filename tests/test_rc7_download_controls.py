"""Admission and collection controls using a synthetic organizer and local files."""
import ctypes
import os
import unittest
from concurrent.futures import Future
from ctypes import wintypes
from unittest.mock import patch

import test_nexus_downloads as fx
from mo2_codex_bridge import nexus_downloads as nd


class DownloadLifecycle(unittest.TestCase):
    def setUp(self):
        self.f = fx.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.bridge = self.f.bridge
        self.native = self.f.native

    def successor(self):
        self.native.category = 3
        return self.f.start(mode="premium", url=fx.FILE_URL.replace("file_id=42", "file_id=43"))

    def test_expired_catalog_result_does_not_get_a_second_lifetime(self):
        future = Future()
        with patch.object(self.bridge.executor, "submit", return_value=future):
            self.assertEqual(self.bridge.files({"url": fx.MOD_URL})["status"], "pending")
        future.set_result(fx.CATALOG)
        self.f.now += 3600
        self.bridge.catalog = lambda *_: {"files": []}
        with self.assertRaisesRegex(ValueError, "category"):
            self.f.start(mode="premium")
        self.assertEqual(self.bridge.files({"url": fx.MOD_URL})["total"], 0)
        self.assertFalse(self.native.queued)
        self.assertFalse(self.bridge.store.exists())

    def test_late_collection_keeps_only_the_remaining_time(self):
        future = Future()
        with patch.object(self.bridge.executor, "submit", return_value=future):
            self.bridge.files({"url": fx.MOD_URL})
        future.set_result(fx.CATALOG)
        self.bridge.catalog = lambda *_: {"files": []}
        self.f.now += nd._LOOKUP_TTL - 1
        self.assertEqual(self.bridge.files({"url": fx.MOD_URL})["total"], 3)
        self.f.now += 1
        self.assertEqual(self.bridge.files({"url": fx.MOD_URL})["total"], 0)

    def test_metadata_expires_during_final_revalidation(self):
        def expire():
            if self.bridge._pacing_marker() is not None:
                self.f.now += nd._LOOKUP_TTL
        row = self.f.start(mode="premium", revalidate=expire)
        self.assertEqual(row["status"], "submission_blocked")
        self.assertFalse(row["new_download_submitted"])
        self.assertIn("download_id", row)
        self.assertNotIn("request_id_hint", row)
        self.assertFalse(self.native.queued)

    def test_terminal_provisional_response_distinguishes_job_and_download(self):
        self.native.delayed = []
        first = self.f.start(mode="premium")
        self.assertEqual(first["status"], "file_lookup_pending")
        self.assertIn("fresh request_id", first["request_id_hint"])
        self.assertIn("replay", first["request_id_hint"])
        self.assertNotIn("download_id", first)
        self.assertFalse(first["new_download_submitted"])
        self.native.delayed[0]()
        active = self.f.start(mode="premium")
        self.assertEqual(active["download_id"], first["provisional_download_id"])
        self.assertNotIn("request_id_hint", active)
        self.assertEqual(len(self.native.queued), 1)

    def test_rate_limit_has_a_continuation_for_both_premium_writes(self):
        delay = self.bridge._rate_limited(7)
        with patch.object(self.bridge, "_public_backoff", return_value=delay):
            first = self.f.start(mode="premium")
        self.assertFalse(self.native.queued)
        self.assertFalse(self.bridge.store.exists())
        active = self.f.start(mode="premium")
        self.assertEqual(self.f.status(active["download_id"])["status"], "no_archive")
        with patch.object(self.bridge, "_public_backoff", return_value=delay):
            retry = self.f.retry(active["download_id"])
        self.assertEqual(len(self.native.queued), 1)
        for row in (first, retry):
            self.assertEqual(row["status"], "rate_limited")
            self.assertEqual(row["retry_after_seconds"], 7)
            self.assertEqual(row["next_read_only_check"]["action"], "nexus_files")
            self.assertFalse(row["new_download_submitted"])
            self.assertIn("fresh request_id", row["request_id_hint"])
            self.assertNotIn("download_id", row)
        self.assertEqual(first["provisional_download_id"], active["download_id"])
        self.assertEqual(retry["previous_download_id"], active["download_id"])
        successor = self.f.retry(active["download_id"])
        self.assertEqual(retry["provisional_download_id"], successor["download_id"])
        self.assertEqual(len(self.native.queued), 2)

    def test_expiry_during_ready_check_preserves_a_clean_retry(self):
        original = self.bridge._wait_for_disk

        def late(operation, *args, **kwargs):
            result = original(operation, *args, **kwargs)
            if operation is nd.revalidate_nexus_start_baseline:
                self.f.now += nd._LOOKUP_TTL
            return result

        with patch.object(self.bridge, "_wait_for_disk", side_effect=late):
            with self.assertRaisesRegex(ValueError, "expired"):
                self.f.start(mode="premium")
        self.assertFalse(self.native.queued)
        self.assertFalse(self.bridge.store.exists())
        self.assertEqual(self.f.start(mode="premium")["status"], "tracking_native_request")
        self.assertEqual(len(self.native.queued), 1)

    def test_bounded_final_wait_cancels_without_returning_a_path_or_retry_hint(self):
        receipt = self.f.start()["download_id"]
        self.f.make_download("Exact.zip")
        requests = ((self.bridge.find_archive, {"items": [{"url": fx.FILE_URL}]}),
                    (self.bridge.status, {"download_id": receipt}))
        for function, params in requests:
            waiting = function(params)
            self.assertEqual(waiting["status"], "checking_archive")
            future = Future()
            with (patch.object(self.bridge.disk_executor, "submit", return_value=future),
                  patch.object(self.bridge, "wait_until", return_value=False) as wait):
                result = function(waiting["next_read_only_check"]["params"])
            self.assertTrue(future.cancelled())
            self.assertEqual(wait.call_args.args[1], nd._DOWNLOAD_DISK_WAIT_MS)
            self.assertEqual(result["status"], "unverified")
            self.assertEqual(result["reason"], "archive_recheck_timeout")
            for key in ("archive", "items", "next_read_only_check"):
                self.assertNotIn(key, result)
        self.assertEqual(self.f.status(receipt)["status"], "verified")
        self.assertFalse(self.native.queued)

    def test_slow_marker_check_preserves_full_fallback_wait(self):
        def slow():
            if self.bridge._pacing_marker():
                self.f.now += 7
        first = self.f.start(mode="premium", revalidate=slow)
        row = self.f.status(first["download_id"])
        self.assertEqual(row["status"], "no_archive")
        self.assertEqual(row["next_read_only_check"]["params"], {"compact": True})
        delayed = self.successor()
        self.assertEqual(delayed["status"], "download_paced")
        self.assertEqual(delayed["retry_after_seconds"], 5)
        self.assertEqual(delayed["next_read_only_check"], {"action": "snapshot", "params": {"compact": True}})
        self.assertIn("fresh request_id", delayed["request_id_hint"])
        self.f.now += 5
        self.assertEqual(self.successor()["status"], "tracking_native_request")
        self.assertEqual(len(self.native.queued), 2)

    def test_uncertain_slow_call_does_not_release_same_file_retry(self):
        real = self.native.prepare_queue
        def prepare(*args):
            queue = real(*args)
            def delayed():
                self.f.now += 6
                queue()
            return delayed
        self.native.crash = True
        with patch.object(self.native, "prepare_queue", side_effect=prepare):
            first = self.f.start(mode="premium")
        self.assertEqual(first["status"], "submission_uncertain")
        self.assertNotIn("request_id_hint", first)
        self.native.crash = False
        held = self.f.retry(first["download_id"], wait=False)
        self.assertEqual(held["status"], "download_paced")
        self.assertEqual(held["retry_after_seconds"], 5)
        self.assertEqual(len(self.native.queued), 1)
        self.assertEqual(self.f.retry(first["download_id"])["status"], "tracking_native_request")

    def check_late_busy(self, field):
        first = self.f.start(mode="premium")
        self.assertEqual(self.f.status(first["download_id"])["status"], "no_archive")
        self.f.now += 6
        original = self.bridge._wait_for_disk
        def change(operation, *args, **kwargs):
            result = original(operation, *args, **kwargs)
            if operation is nd.revalidate_nexus_start_baseline and len(list(self.bridge.store.glob("*.json"))) == 2:
                setattr(self.native, field, False)
            return result
        with patch.object(self.bridge, "_wait_for_disk", side_effect=change):
            row = self.successor()
        self.assertFalse(getattr(self.native, field))
        self.assertEqual(row["status"], "submission_blocked")
        self.assertFalse(row["new_download_submitted"])
        self.assertEqual(len(self.native.queued), 1)

    def test_last_wait_invalidates_idle_queue(self):
        self.check_late_busy("idle")

    def test_last_wait_invalidates_single_instance(self):
        self.check_late_busy("single_instance")

    def test_confirmed_transfer_can_overlap(self):
        first = self.f.start(mode="premium")
        self.f.make_download("Ready.zip")
        self.assertEqual(self.f.status(first["download_id"])["status"], "verified")
        self.native.idle = False
        self.f.now += 5
        self.assertEqual(self.successor()["status"], "tracking_native_request")
        self.assertEqual(len(self.native.queued), 2)

    def test_missing_local_root_never_starts_a_worker(self):
        with patch.object(self.bridge, "_scope", return_value=("skyrimspecialedition", "skyrimse", "relative-folder")):
            with self.assertRaisesRegex(ValueError, "Downloads path"):
                self.bridge.find_archive({"items": [{"url": fx.FILE_URL}]})
        self.assertFalse(self.bridge.existing_checks)

    def test_tool_starts_after_batch_verification(self):
        self.f.make_download("Alpha.zip")
        request = {"items": [{"url": fx.FILE_URL}, {"url": fx.MOD_URL, "file_id": 41}]}
        wait = self.bridge._wait_for_disk
        def start_tool(*args, **kwargs):
            approved = wait(*args, **kwargs)
            self.assertTrue(approved)
            self.bridge.read_blocked = lambda: True
            return approved
        with patch.object(self.bridge, "_wait_for_disk", side_effect=start_tool):
            self.assertEqual(self.bridge.find_archive(request)["status"], "checking_archive")
            result = self.bridge.find_archive(request)
        self.assertEqual(result["reason"], "game_or_tool_running")
        self.assertFalse({"items", "archive"} & result.keys())

    def check_unreadable(self, file_id):
        request = {"download_id": self.f.start()["download_id"]}
        path = self.f.make_download("Shared.zip", file_id=file_id)
        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        opener = dll.CreateFileW
        opener.restype = wintypes.HANDLE
        opener.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                           wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
        dll.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = opener(str(path) + ".meta", 0x80000000, 0, None, 3, 0x80, None)
        self.assertNotEqual(handle, ctypes.c_void_p(-1).value)
        try:
            rows = []
            for _ in range(3):
                rows.append(self.bridge.status(request))
                if rows[-1]["status"] != "checking_archive":
                    break
            self.assertEqual(rows[-1]["status"], "unverified")
            self.assertEqual(rows[-1]["reason"], "download_identity_unverified")
            self.assertNotIn("next_read_only_check", rows[-1])
            self.assertFalse(self.bridge.checks)
            self.assertFalse(any("archive" in r or "queue_idle" in r for r in rows))
        finally:
            self.assertTrue(dll.CloseHandle(handle))
        final = self.f.status(request["download_id"])
        self.assertEqual(final["status"], "verified" if file_id == 42 else "no_archive")
        self.assertFalse(self.native.queued)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_locked_target_does_not_reschedule_forever(self):
        self.check_unreadable(42)

    @unittest.skipUnless(os.name == "nt", "Windows file sharing")
    def test_locked_other_does_not_reschedule_forever(self):
        self.check_unreadable(45)
