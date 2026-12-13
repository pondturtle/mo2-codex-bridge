"""Archive delivery I/O and advisory polling on disposable downloads only."""
from concurrent.futures import Future
import mmap
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive, nexus_file_identity as identity
import test_nexus_downloads as fixtures


def batch(*ids):
    return {"items": [{"url": fixtures.MOD_URL, "file_id": n} for n in ids], "compact": True}


class ArchiveTests(TestCase):
    def setUp(self):
        self.f = fixtures.DownloadsFixture()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.bridge = self.f.bridge
        self.find = self.bridge.find_archive

    def observe(self, params):
        first = self.find(params)
        self.assertEqual(first["status"], "checking_archive")
        self.assertNotIn("retry_after_seconds", first)  # Synchronous executor finished.
        return first["next_read_only_check"]["params"]

    def files(self):
        self.f.make_download("Target.7z", file_id=42)
        self.f.make_download("Second.zip", file_id=43)
        return Path(str(self.f.make_download("Other.zip", file_id=41)) + ".meta")

    @skipUnless(os.name == "nt", "Windows journal and handoff")
    @patch.object(identity, "_file_usn", lambda handle: "731")
    def test_batch_keeps_exact_byte_rechecks_and_joint_pins(self):
        rival = self.files()
        params = self.observe(batch(42, 43))
        with (patch.object(archive, "_metadata_bytes", wraps=archive._metadata_bytes) as reads,
              patch.object(archive, "pinned_path_change_signature",
                           wraps=identity.pinned_path_change_signature) as pins):
            result = self.find(params)
        self.assertEqual([r["status"] for r in result["items"]], ["verified"] * 2)
        self.assertEqual(reads.call_count, 2)  # Full census reread of both selected sidecars.
        worker = [c.args[0] for c in pins.call_args_list if c.kwargs.get("held") is None]
        owner = [c.args[0] for c in pins.call_args_list if c.kwargs.get("held") is not None]
        self.assertEqual(worker, [rival])
        self.assertIn(rival, owner)
        self.assertEqual(len(owner), 5)

    @patch.object(identity, "_file_usn", lambda handle: "731")
    def test_mixed_results_do_not_use_fast_path(self):
        self.files()
        self.f.make_download("Another.zip", file_id=41)
        params = self.observe(batch(42, 41, 44))
        with patch.object(archive, "_metadata_bytes", wraps=archive._metadata_bytes) as reads:
            result = self.find(params)
        self.assertEqual([r["status"] for r in result["items"]], ["verified", "ambiguous", "not_found"])
        self.assertEqual(reads.call_count, 4)
        self.assertNotIn("archive", result["items"][1])

    @skipUnless(os.name == "nt", "Windows journal and handoff")
    def test_missing_journal_keeps_every_byte_check_and_pin(self):
        self.files()
        with patch.object(identity, "_file_usn", return_value=None):
            params = self.observe(batch(42, 43))
            with patch.object(archive, "_metadata_bytes", wraps=archive._metadata_bytes) as reads:
                result = self.find(params)
        self.assertEqual([r["status"] for r in result["items"]], ["verified"] * 2)
        self.assertEqual(reads.call_count, 6)  # All sidecars at worker recheck and pin.

    @skipUnless(os.name == "nt", "Windows journal and handoff")
    @patch.object(identity, "_file_usn", lambda handle: "731")
    def test_unrelated_open_writer_or_lost_usn_blocks_whole_batch(self):
        rival = self.files()
        for blocker in (lambda: rival.open("r+b"), lambda: patch.object(identity, "_file_usn", return_value=None)):
            params = self.observe(batch(42, 43))
            with blocker():
                result = self.find(params)
            self.assertEqual(result["status"], "unverified")
            self.assertNotIn("items", result)
            self.assertEqual(self.find(self.observe(params))["status"], "complete")

    @skipUnless(os.name == "nt", "Windows journal and handoff")
    def test_mapped_unrelated_edit_with_restored_mtime_cannot_hide_a_duplicate(self):
        rival = self.files()
        with patch.object(archive, "_directory_signature", return_value=["constant"]):
            params = self.observe(batch(42, 43))
            stamp = rival.stat()
            with rival.open("r+b") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE) as view:
                view[:] = view[:].replace(b"fileID=41", b"fileID=42")
                view.flush()
            os.utime(rival, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            stale = self.find(params)
            self.assertEqual(stale["status"], "unverified")
            self.assertNotIn("items", stale)
            result = self.find(self.observe(params))
            self.assertEqual([r["status"] for r in result["items"]], ["ambiguous", "verified"])

    def test_single_and_batch_pending_guidance_keeps_exact_continuation_and_one_worker(self):
        self.files()
        for params in ({"url": fixtures.FILE_URL}, batch(42, 43), dict(batch(43, 42), compact=False)):
            self.check_guidance(self.find, params, "complete" if "items" in params else "verified")

    def test_tracked_guidance_includes_original_id_and_reports_failures(self):
        receipt = self.f.start()
        self.files()
        params = {"download_id": receipt["download_id"], "compact": True}
        self.check_guidance(self.bridge.status, params, "verified")
        self.check_guidance(self.bridge.status, params, "unverified", fail=True)

    def check_guidance(self, method, params, status, *, fail=False):
        work = Future()
        with patch.object(self.bridge.executor, "submit", return_value=work) as start:
            first = method(params)
            check = first["next_read_only_check"]
            for delay in (0.25, 1, 1):
                self.assertEqual(first["retry_after_seconds"], delay)
                self.assertEqual(first["status"], "checking_archive")
                self.assertEqual(first["result_retention_seconds"], 180)
                self.assertEqual(first["next_read_only_check"], check)
                first = method(check["params"])
            start.assert_called_once()
            if fail:
                work.set_exception(ValueError("synthetic delivery error"))
            else:
                op, *args = start.call_args.args
                work.set_result(op(*args, **start.call_args.kwargs))
        # The hint is not a gate. Collect immediately, without advancing the clock.
        result = method(check["params"])
        self.assertEqual(result["status"], status)
        self.assertNotIn("retry_after_seconds", result)
        if "download_id" in params:
            self.assertEqual(result["download_id"], params["download_id"])
        if fail:
            self.assertIn("message", result)
        elif not params.get("compact"):
            self.assertIn("archive_timings_ms", result)

    def test_fresh_progress_observation_resets_guidance_and_preserves_reason(self):
        receipt = self.f.start()
        params = {"download_id": receipt["download_id"], "compact": True}
        self.assertEqual(self.bridge.status(params)["status"], "checking_archive")
        with (patch.object(self.bridge, "_check_tracked_delivery", return_value={"_refresh": "progress_changed"}),
              patch.object(self.bridge, "_submit_optional_disk", return_value=Future())):
            refresh = self.bridge.status(params)
            self.assertEqual(refresh["retry_after_seconds"], 0.25)
            self.assertEqual(refresh["reason"], "progress_changed")
            self.assertIn("message", refresh)
            self.assertEqual(refresh["next_read_only_check"]["params"], params)
            self.assertEqual(self.bridge.status(params)["retry_after_seconds"], 1)
        self.bridge.cancel_archive_reads()
        self.assertFalse(self.bridge.checks)
        self.assertNotIn("retry_after_seconds", self.bridge.status(params))
