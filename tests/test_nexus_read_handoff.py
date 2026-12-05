"""Verify the read-only handoff with ordinary Windows files and stored evidence."""
import os
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive, nexus_file_identity as identity
import test_nexus_archive as fixtures
import test_nexus_downloads as downloads


class NexusReadHandoffTests(TestCase):
    def setUp(self):
        self.fixture = fixtures.NexusArchiveTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.selected = self.fixture.download()

    def handoff(self):
        outcome = self.fixture.inspect()
        self.assertEqual(outcome["status"], "verified")
        proof = {}
        self.assertTrue(archive.revalidate_verified_archive(
            self.fixture.root, fixtures.TARGET, self.fixture.baseline, outcome, handoff=proof,
        ))
        return proof

    def current(self, proof, *, read_only=True):
        return archive.current_nexus_handoff(
            self.fixture.root, self.fixture.baseline, proof, read_only=read_only,
        )

    @skipUnless(os.name == "nt", "Windows pinned-handle path")
    def test_large_read_only_handoff_avoids_two_path_probes_per_leaf(self):
        for index in range(999):
            self.fixture.metadata(f"Unrelated {index}.zip", fileID="318")
        proof = self.handoff()
        lstat = Path.lstat
        leaves = 0

        def count_path(path, *args, **kwargs):
            nonlocal leaves
            if path.parent == self.fixture.root:
                leaves += 1
            return lstat(path, *args, **kwargs)

        with patch.object(Path, "lstat", count_path), patch.object(
            identity, "_raw_windows_file", wraps=identity._raw_windows_file,
        ) as handles, patch.object(identity, "file_handle_signature", wraps=identity.file_handle_signature) as fstat:
            self.assertTrue(self.current(proof, read_only=False))
            self.assertEqual(leaves, 2002)
            self.assertEqual(handles.call_count, 1001)
            leaves = 0
            handles.reset_mock()
            fstat.reset_mock()
            self.assertTrue(self.current(proof))
            self.assertEqual(leaves, 0)
            self.assertEqual(handles.call_count, 1001)
            fstat.assert_not_called()

    def test_late_competing_sidecar_with_restored_last_write_time_is_rejected(self):
        self.fixture.download("Competitor.zip", fileID="318")
        sidecar = self.fixture.root / "Competitor.zip.meta"
        proof = self.handoff()
        info = sidecar.stat()
        old = sidecar.read_bytes()
        self.assertIn(b"fileID=318", old)
        new = old.replace(b"fileID=318", b"fileID=319")
        self.assertEqual(len(old), len(new))
        sidecar.write_bytes(new)
        os.utime(sidecar, ns=(info.st_atime_ns, info.st_mtime_ns))
        self.assertEqual(sidecar.stat().st_mtime_ns, info.st_mtime_ns)
        self.assertFalse(self.current(proof))

    def test_late_partial_is_rejected_even_with_unchanged_directory_signature(self):
        proof = self.handoff()
        partial = self.selected.with_name(self.selected.name + ".unfinished")
        partial.write_bytes(b"partial")
        with patch.object(archive, "_directory_signature", return_value=proof["directory"]):
            self.assertFalse(self.current(proof))

    @skipUnless(os.name == "nt", "Windows file sharing semantics")
    def test_sidecar_open_for_writing_is_rejected(self):
        proof = self.handoff()
        sidecar = self.selected.with_name(self.selected.name + ".meta")
        with sidecar.open("r+b"):
            self.assertFalse(self.current(proof))
        self.assertTrue(self.current(proof))

    def test_same_size_replacement_at_old_path_is_rejected(self):
        proof = self.handoff()
        info = self.selected.stat()
        replacement = self.selected.with_name("replacement.tmp")
        replacement.write_bytes(self.selected.read_bytes())
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        replacement.replace(self.selected)
        self.assertFalse(self.current(proof))

    def test_external_hard_link_to_sidecar_is_rejected(self):
        proof = self.handoff()
        sidecar = self.selected.with_name(self.selected.name + ".meta")
        try:
            os.link(sidecar, self.fixture.root.parent / "outside.meta")
        except (NotImplementedError, PermissionError) as error:
            self.skipTest(f"Hard links unavailable in this test environment: {error}")
        self.assertFalse(self.current(proof))


class NexusReadHandoffScopeTests(TestCase):
    def setUp(self):
        self.fixture = downloads.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)

    def test_completed_archive_reads_report_evidence_and_final_recheck_phases(self):
        manual = self.fixture.start()
        self.fixture.make_download("Manual.zip")
        bridge = self.fixture.bridge
        phases = []
        bridge.report_job_phase = phases.append
        lookup = {"url": downloads.FILE_URL}
        self.assertEqual(bridge.find_archive(lookup)["status"], "checking_archive")
        for result in (bridge.find_archive(lookup), self.fixture.status(manual["download_id"])):
            self.assertEqual(result["status"], "verified")
            timings = result["archive_timings_ms"]
            self.assertEqual(set(timings), {"background_verification", "delivery_evidence", "gui_file_recheck"})
            self.assertTrue(all(isinstance(value, (float, int)) and value >= 0 for value in timings.values()))
        self.assertEqual(phases, ["collecting-nexus-evidence", "rechecking-nexus-result"] * 2)

    def test_observation_uses_pinned_check_and_pacing_keeps_full_handoff(self):
        manual = self.fixture.start()
        self.fixture.make_download("Manual.zip")
        with patch.object(archive, "pinned_path_change_signature", wraps=identity.pinned_path_change_signature) as read:
            result = self.fixture.status(manual["download_id"])
            self.assertEqual(result["status"], "verified")
            self.assertEqual(read.call_count, 2)

        self.fixture.native.category = 4
        premium = self.fixture.start(mode="premium", url=downloads.MOD_URL + "?file_id=41")
        self.assertEqual(premium["status"], "tracking_native_request")
        self.fixture.make_download("Premium.zip", file_id=41)
        with patch.object(archive, "pinned_path_change_signature", wraps=identity.pinned_path_change_signature) as read:
            result = self.fixture.status(premium["download_id"])
            self.assertEqual(result["status"], "verified")
            self.assertIn("confirmed", self.fixture.bridge.pacing)
            read.assert_not_called()
