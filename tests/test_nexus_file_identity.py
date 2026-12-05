"""Metadata-only observations for Windows Nexus file handoffs."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import nexus_file_identity as evidence


class NexusFileIdentityTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "Simple archive (\u017e).zip"
        self.path.write_bytes(b"first payload")

    def test_metadata_only_signature_matches_open_read_handle(self):
        with self.path.open("rb") as stream:
            signature = evidence.file_handle_signature(stream.fileno())
            self.assertEqual(len(signature), 6)
            self.assertEqual(signature[-1], str(evidence.file_change_time(stream.fileno())))
            self.assertEqual(evidence.path_change_signature(self.path), signature)
            self.assertEqual(stream.tell(), 0)

    def test_same_size_rewrite_with_restored_last_write_time_differs(self):
        before = self.path.stat()
        signature = evidence.path_change_signature(self.path)
        sleep(0.03)
        self.path.write_bytes(b"other payload")
        os.utime(self.path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = self.path.stat()
        self.assertEqual((after.st_ino, after.st_size, after.st_mtime_ns),
                         (before.st_ino, before.st_size, before.st_mtime_ns))
        observed = evidence.path_change_signature(self.path)
        self.assertEqual(observed[:-1], signature[:-1])
        self.assertNotEqual(observed[-1], signature[-1])

    def test_replacement_at_same_name_and_mtime_is_distinguished(self):
        before = self.path.stat()
        signature = evidence.path_change_signature(self.path)
        replacement = self.path.with_name("replacement.zip")
        replacement.write_bytes(self.path.read_bytes())
        os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(self.path)
        observed = evidence.path_change_signature(self.path)
        self.assertEqual(observed[2:4], signature[2:4])
        self.assertNotEqual(observed[1], signature[1])

    def test_missing_directory_and_link_evidence_fail_conservatively(self):
        with self.assertRaises(FileNotFoundError):
            evidence.path_change_signature(self.path.with_name("missing.zip"))
        with self.assertRaisesRegex(ValueError, "Linked or nonregular"):
            evidence.path_change_signature(self.path.parent)
        real = self.path.lstat()
        link = SimpleNamespace(st_mode=real.st_mode, st_nlink=2, st_ino=real.st_ino,
                               st_file_attributes=getattr(real, "st_file_attributes", 0))
        with patch.object(Path, "lstat", return_value=link):
            with self.assertRaisesRegex(ValueError, "Linked or nonregular"):
                evidence.path_change_signature(self.path)
        link.st_nlink = 1
        link.st_file_attributes |= 0x400
        with patch.object(Path, "lstat", return_value=link):
            with self.assertRaisesRegex(ValueError, "Linked or nonregular"):
                evidence.path_change_signature(self.path)

    @unittest.skipUnless(os.name == "nt", "Metadata-only handle access is Windows-specific")
    def test_windows_metadata_handle_cannot_read_payload_bytes(self):
        fd = evidence.open_windows_file(self.path, access=0x80, sharing=7)
        try:
            self.assertEqual(evidence.file_handle_signature(fd), evidence.path_change_signature(self.path))
            with self.assertRaises(OSError):
                os.read(fd, 1)
        finally:
            os.close(fd)

    @unittest.skipUnless(os.name == "nt", "Native handle identity is Windows-specific")
    def test_pinned_native_signature_matches_worker_with_old_last_write_time(self):
        value = 1234567890123456700
        os.utime(self.path, ns=(value, value))
        with self.path.open("rb") as stream:
            expected = evidence.file_handle_signature(stream.fileno())
        self.assertEqual(evidence.pinned_path_change_signature(self.path), expected)

    @unittest.skipUnless(os.name == "nt", "FileIdInfo is Windows-specific")
    def test_unsupported_native_identity_keeps_restricted_pinned_fallback(self):
        expected = evidence.path_change_signature(self.path)
        kernel = evidence.windows_files()

        class NoFileIdInfo:
            def __getattr__(self, name):
                return getattr(kernel, name)

            @staticmethod
            def GetFileInformationByHandleEx(handle, kind, output, size):
                if kind == evidence._FILE_ID_INFO:
                    return False
                return kernel.GetFileInformationByHandleEx(handle, kind, output, size)

        with (patch.object(evidence, "windows_files", return_value=NoFileIdInfo()),
              patch.object(evidence, "open_windows_file", wraps=evidence.open_windows_file) as fallback):
            self.assertEqual(evidence.pinned_path_change_signature(self.path), expected)
            fallback.assert_called_once_with(self.path, access=0x81, sharing=1)

    @unittest.skipUnless(os.name == "nt", "File type query is Windows-specific")
    def test_pinned_native_signature_rejects_non_disk_handles(self):
        kernel = evidence.windows_files()

        class NonDisk:
            def __getattr__(self, name):
                return getattr(kernel, name)

            @staticmethod
            def GetFileType(handle):
                return 3  # FILE_TYPE_PIPE

        with patch.object(evidence, "windows_files", return_value=NonDisk()):
            with self.assertRaisesRegex(ValueError, "Linked or nonregular"):
                evidence.pinned_path_change_signature(self.path)

    @unittest.skipUnless(os.name == "nt", "File sharing modes are Windows-specific")
    def test_deny_writers_refuses_an_open_writer_then_accepts_the_closed_file(self):
        writer = evidence.open_windows_file(self.path, access=0x40000000, sharing=7)
        try:
            self.assertEqual(len(evidence.path_change_signature(self.path)), 6)
            with self.assertRaises(PermissionError) as error:
                evidence.path_change_signature(self.path, deny_writers=True)
            self.assertEqual(error.exception.winerror, 32)  # ERROR_SHARING_VIOLATION
        finally:
            os.close(writer)
        self.assertEqual(evidence.path_change_signature(self.path, deny_writers=True),
                         evidence.path_change_signature(self.path))

    @unittest.skipUnless(os.name == "nt", "FILE_BASIC_INFO is Windows-specific")
    def test_no_windows_change_time_rejects_the_observation(self):
        previous = evidence.windows_files()

        class Stub:
            def __getattr__(self, name):
                return getattr(previous, name)

            @staticmethod
            def GetFileInformationByHandleEx(handle, kind, output, size):
                if kind == 0:
                    return True  # Leave ChangeTime zero.
                return previous.GetFileInformationByHandleEx(handle, kind, output, size)

        with patch.object(evidence, "windows_files", return_value=Stub()):
            with self.assertRaisesRegex(ValueError, "stable change timestamp"):
                evidence.path_change_signature(self.path)
