"""Read-only fixture tests for exact MO2 transfer-start evidence."""
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive as archive


TARGET = {"game": "skyrimspecialedition", "game_short": "SkyrimSE", "mod_id": 91, "file_id": 42}
PARTIAL = "Exact.7z.unfinished"


class NexusTransferStartTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.baseline = archive.capture_archive_baseline(self.root, TARGET)

    def observe(self, target=TARGET, **kwargs):
        return archive.capture_nexus_transfer_start(self.root, target, self.baseline, **kwargs) is not None

    def sidecar(self, name, *, file_id=42, paused="false", removed="false"):
        (self.root / (name + ".meta")).write_text(
            f"[General]\nrepository=Nexus\ngameName=SkyrimSE\nmodID=91\nfileID={file_id}\n"
            f"paused={paused}\nremoved={removed}\n", encoding="utf-8")

    def file(self, name, **metadata):
        path = self.root / name
        path.write_bytes(b"payload")
        self.sidecar(name, **metadata)
        return path

    def test_exact_partial_proves_start_without_opening_or_hashing_payload(self):
        self.file(PARTIAL)
        self.file("Similar.7z.unfinished", file_id=43)
        sha256 = archive.hashlib.sha256

        def metadata_hash(raw=b""):
            self.assertTrue(raw.startswith(b"[General]"), "The transfer payload was hashed")
            return sha256(raw)

        with (patch.object(archive, "_read_handle", wraps=archive._read_handle) as read_handle,
              patch.object(archive.hashlib, "sha256", side_effect=metadata_hash)):
            self.assertTrue(self.observe())
        self.assertTrue(read_handle.call_args_list)
        for call in read_handle.call_args_list:
            self.assertEqual(call.args[0].suffix, ".meta")

    def test_exact_finished_archive_accepts_known_or_unknown_size_and_old_partial_sidecar(self):
        self.sidecar(PARTIAL)
        self.file("Exact.7z")
        self.assertTrue(self.observe())
        self.assertTrue(self.observe(dict(TARGET, size_bytes=7)))
        self.assertFalse(self.observe(dict(TARGET, size_bytes=8)))
        (self.root / "Exact.7z").write_bytes(b"")
        self.assertFalse(self.observe())

    def test_requires_actual_positive_payload_and_exact_current_sidecar(self):
        self.sidecar(PARTIAL)
        self.assertFalse(self.observe())
        payload = self.root / PARTIAL
        payload.touch()
        self.assertFalse(self.observe())
        payload.write_bytes(b"payload")
        for fields in ({"paused": "true"}, {"removed": "true"}, {"file_id": 43}):
            with self.subTest(fields=fields):
                self.sidecar(PARTIAL, **fields)
                self.assertFalse(self.observe())
        self.sidecar(PARTIAL)
        self.sidecar("Exact.7z")
        self.assertFalse(self.observe())

    def test_existing_alias_and_two_exact_transfers_are_not_new_unique_evidence(self):
        self.file(PARTIAL, file_id=43)
        self.baseline = archive.capture_archive_baseline(self.root, TARGET)
        self.sidecar(PARTIAL)
        self.assertFalse(self.observe())
        self.file("Duplicate.zip")
        self.assertFalse(self.observe())

    def test_hardlinked_or_cancelled_evidence_is_rejected(self):
        payload = self.file(PARTIAL)
        self.assertFalse(self.observe(cancelled=lambda: True))
        lstat = Path.lstat

        def linked_lstat(path, *args, **kwargs):
            info = lstat(path, *args, **kwargs)
            if path == payload:
                return SimpleNamespace(st_mode=info.st_mode, st_ino=info.st_ino, st_nlink=2)
            return info

        with patch.object(Path, "lstat", linked_lstat):
            self.assertFalse(self.observe())

    def test_partial_can_grow_without_changing_filesystem_identity(self):
        payload = self.file(PARTIAL)
        scan = archive._scan

        def grow_on_rescan(*args, **kwargs):
            result = scan(*args, **kwargs)
            if observer.call_count == 2:
                with payload.open("ab") as stream:
                    stream.write(b"more")
            return result

        with patch.object(archive, "_scan", side_effect=grow_on_rescan) as observer:
            self.assertTrue(self.observe())

    def test_known_size_limits_partial_during_capture_and_final_recheck(self):
        payload = self.file(PARTIAL)
        target = dict(TARGET, size_bytes=9)
        proof = archive.capture_nexus_transfer_start(self.root, target, self.baseline)
        self.assertIsNotNone(proof)
        with payload.open("ab") as stream:
            stream.write(b"12")
        self.assertTrue(archive.revalidate_nexus_transfer_start(self.root, target, self.baseline, proof))
        with payload.open("ab") as stream:
            stream.write(b"3")
        self.assertFalse(archive.revalidate_nexus_transfer_start(self.root, target, self.baseline, proof))
        self.assertFalse(self.observe(target))

    def test_unrelated_unidentified_zip_never_blocks_exact_transfer_start(self):
        self.file(PARTIAL)
        (self.root / "unrelated.zip").write_bytes(b"other")
        proof = archive.capture_nexus_transfer_start(self.root, TARGET, self.baseline, expected_name="Exact.7z")
        self.assertIsNotNone(proof)
        # A second unrelated import after the worker returned does not create an exact candidate.
        (self.root / "another.zip").write_bytes(b"other")
        self.assertTrue(archive.revalidate_nexus_transfer_start(self.root, TARGET, self.baseline, proof,
                                                               expected_name="Exact.7z"))
        (self.root / "1_Exact.7z").write_bytes(b"unknown")
        self.assertFalse(archive.revalidate_nexus_transfer_start(self.root, TARGET, self.baseline, proof,
                                                                expected_name="Exact.7z"))
        self.assertFalse(self.observe(expected_name="Exact.7z"))

    def test_final_recheck_rejects_replaced_payload_or_competing_metadata(self):
        payload = self.file(PARTIAL)
        self.file("Unrelated.zip", file_id=43)
        verify = lambda proof: archive.revalidate_nexus_transfer_start(self.root, TARGET, self.baseline, proof)
        proof = archive.capture_nexus_transfer_start(self.root, TARGET, self.baseline)
        self.assertTrue(verify(proof))
        payload.rename(payload.with_name("retired"))
        payload.write_bytes(b"payload")
        self.assertFalse(verify(proof))
        proof = archive.capture_nexus_transfer_start(self.root, TARGET, self.baseline)
        self.assertTrue(verify(proof))
        self.sidecar("Unrelated.zip")
        self.assertFalse(verify(proof))

    def test_final_recheck_refuses_pause_and_accepts_fresh_completion_proof(self):
        payload = self.file(PARTIAL)
        capture = lambda: archive.capture_nexus_transfer_start(self.root, TARGET, self.baseline)
        verify = lambda proof: archive.revalidate_nexus_transfer_start(self.root, TARGET, self.baseline, proof)
        proof = capture()
        self.sidecar(PARTIAL, paused="true")
        self.assertFalse(verify(proof))
        self.assertIsNone(capture())
        payload.rename(self.root / "Exact.7z")
        self.sidecar("Exact.7z")
        self.assertFalse(verify(proof))
        completed = capture()
        self.assertIsNotNone(completed)
        self.assertTrue(verify(completed))

    def test_numbered_exact_transfer_can_coexist_with_a_known_other_original(self):
        self.file("Exact.7z", file_id=43)
        self.baseline = archive.capture_archive_baseline(self.root, TARGET)
        self.file("1_Exact.7z.unfinished")
        proof = archive.capture_nexus_transfer_start(self.root, TARGET, self.baseline, expected_name="Exact.7z")
        self.assertIsNotNone(proof)
        self.assertTrue(archive.revalidate_nexus_transfer_start(self.root, TARGET, self.baseline, proof,
                                                               expected_name="Exact.7z"))

    def test_refuses_directory_change_and_competing_metadata_rewrite(self):
        self.file(PARTIAL)
        self.file("Other.7z", file_id=43)
        scan = archive._scan

        def changed_on_scan(*args, **kwargs):
            result = scan(*args, **kwargs)
            if observer.call_count == 1:
                self.sidecar("Other.7z")
            return result

        with patch.object(archive, "_scan", side_effect=changed_on_scan) as observer:
            self.assertFalse(self.observe())

        self.sidecar("Other.7z", file_id=43)

        def paused_during_scan(*args, **kwargs):
            result = scan(*args, **kwargs)
            if observer.call_count == 2:
                self.sidecar(PARTIAL, paused="true")
            return result

        with patch.object(archive, "_scan", side_effect=paused_during_scan) as observer:
            self.assertFalse(self.observe())

        self.sidecar(PARTIAL)

        def changed_directory(*args, **kwargs):
            result = scan(*args, **kwargs)
            if observer.call_count == 2:
                (self.root / "New file").touch()
            return result

        with patch.object(archive, "_scan", side_effect=changed_directory) as observer:
            self.assertFalse(self.observe())
