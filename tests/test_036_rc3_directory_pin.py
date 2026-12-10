"""Exercise the shared directory identity helper independently of removal."""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import nexus_file_identity as identity


class DirectoryPinTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.directory = self.root / 'original'
        self.directory.mkdir()

    def test_pin_refuses_a_file_and_a_reparse_directory_before_opening(self):
        data = self.root / 'file.bin'
        data.write_bytes(b'ordinary file')
        with self.assertRaisesRegex(ValueError, 'ordinary path'):
            with identity.pin_directory(data):
                self.fail('Regular file was pinned as a directory')

        st = self.directory.lstat()
        linked = SimpleNamespace(st_mode=st.st_mode, st_ino=st.st_ino, st_file_attributes=0x400)
        with (patch.object(Path, 'lstat', return_value=linked),
              patch.object(identity, 'open_windows_file') as opened,
              self.assertRaisesRegex(ValueError, 'ordinary path')):
            with identity.pin_directory(self.directory):
                self.fail('Reparse point was pinned as an ordinary directory')
        opened.assert_not_called()

    def test_windows_pin_releases_rename_guard_on_exception(self):
        renamed = self.root / 'renamed'
        with self.assertRaisesRegex(RuntimeError, 'controlled caller error'):
            with identity.pin_directory(self.directory, verify_filesystem=True) as stable:
                self.assertIs(stable, True)
                if os.name == 'nt':
                    with self.assertRaises(PermissionError):
                        self.directory.rename(renamed)
                raise RuntimeError('controlled caller error')
        self.directory.rename(renamed)
        self.assertTrue(renamed.is_dir())

    def test_pin_rejects_a_mismatched_open_directory_and_releases_the_handle(self):
        another = self.root / 'another'
        another.mkdir()
        if os.name == 'nt':
            fd = identity.open_windows_file(another, access=1, sharing=3, directory=True)
        else:
            fd = os.open(another, os.O_RDONLY)
        try:
            with (patch.object(identity, 'os', SimpleNamespace(name='nt', fstat=os.fstat, close=os.close)),
                  patch.object(identity, 'open_windows_file', return_value=fd),
                  self.assertRaisesRegex(ValueError, 'changed while its identity was being pinned')):
                with identity.pin_directory(self.directory):
                    self.fail('Opened handle points to a different directory')
            with self.assertRaises(OSError):
                os.fstat(fd)
        finally:
            # Retire the fixture handle even if a future regression leaves it open.
            try:
                os.close(fd)
            except OSError:
                pass
