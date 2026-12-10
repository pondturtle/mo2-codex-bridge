"""Check real audit append and refusal paths using disposable local files."""

import ctypes
import json
import os
from pathlib import Path
import stat
import struct
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import audit_log
from mo2_codex_bridge.nexus_file_identity import windows_files
import test_client_recovery as recovery_tests


def junction(path, target):
    # Create one NTFS junction in the fixture without launching a shell or
    # requiring permission to create a symbolic link.
    from ctypes import wintypes

    path.mkdir()
    substitute = ('\\??\\' + str(target)).encode('utf-16-le')
    display = str(target).encode('utf-16-le')
    data = struct.pack('<HHHH', 0, len(substitute), len(substitute) + 2, len(display))
    data += substitute + b'\0\0' + display + b'\0\0'
    buf = struct.pack('<IHH', 0xA0000003, len(data), 0) + data
    kernel = windows_files()
    ioctl = kernel.DeviceIoControl
    ioctl.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPVOID, wintypes.DWORD,
                      wintypes.LPVOID, wintypes.DWORD, wintypes.LPDWORD, wintypes.LPVOID]
    ioctl.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x40000000, 7, None, 3, 0x02200000, None)
    if handle in (None, ctypes.c_void_p(-1).value):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        count = wintypes.DWORD()
        if not ioctl(handle, 0x000900A4, ctypes.create_string_buffer(buf), len(buf), None, 0, ctypes.byref(count), None):
            raise ctypes.WinError(ctypes.get_last_error())
    finally:
        kernel.CloseHandle(handle)


class AuditLogTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.data = self.root / 'bridge-data'
        self.data.mkdir()
        self.audit = self.data / 'audit.jsonl'
        self.sentinel = self.root / 'mock-active-file.ini'
        self.sentinel.write_bytes(b'active-file bytes\r\n')

    def check_sentinel(self, before):
        self.assertEqual(self.sentinel.read_bytes(), b'active-file bytes\r\n')
        self.assertEqual(self.sentinel.stat().st_ino, before.st_ino)
        self.assertEqual(self.sentinel.stat().st_mtime_ns, before.st_mtime_ns)

    def test_create_and_preserve_existing_audit_bytes(self):
        audit_log.append_audit(self.data, {'event': 'first'})
        before = self.audit.read_bytes()
        audit_log.append_audit(self.data, {'event': 'second'})
        complete = self.audit.read_bytes()
        self.assertTrue(complete.startswith(before))
        self.assertEqual([json.loads(line) for line in complete.splitlines()], [{'event': 'first'}, {'event': 'second'}])

    def test_linked_directory_alias_is_refused_without_creating_log_in_target(self):
        target = self.root / 'mock-recovery-files'
        target.mkdir()
        outside = target / 'subdir'
        outside.mkdir()
        alias = self.root / 'linked'
        if os.name == 'nt':
            junction(alias, target)
            self.assertTrue(alias.is_junction())
        else:
            alias.symlink_to(target, target_is_directory=True)
        for root, leaf in ((alias, target), (alias / 'subdir', outside)):
            with self.subTest(root=root):
                with self.assertRaises((ValueError, OSError)):
                    audit_log.append_audit(root, {'event': 'must refuse'})
                self.assertFalse((leaf / 'audit.jsonl').exists())

    def test_linked_leaf_is_refused_before_append_open(self):
        before = self.sentinel.stat()
        if os.name != 'nt':
            self.audit.symlink_to(self.sentinel)
            with self.assertRaises(ValueError):
                audit_log.append_audit(self.data, {'event': 'must refuse'})
        else:
            # A file reparse leaf is rejected on its nonfollowing metadata
            # even on Windows hosts without symlink creation privileges.
            self.audit.write_bytes(b'fake reparse leaf')
            original = Path.lstat

            def reparse(entry):
                if entry == self.audit:
                    return SimpleNamespace(st_mode=stat.S_IFREG, st_nlink=1, st_ino=77, st_file_attributes=0x400)
                return original(entry)

            with (patch.object(Path, 'lstat', reparse), patch.object(audit_log, '_open_append') as append):
                with self.assertRaises(ValueError):
                    audit_log.append_audit(self.data, {'event': 'must refuse'})
                append.assert_not_called()
        self.check_sentinel(before)

    def test_replacement_between_lstat_and_open_never_receives_a_row(self):
        self.audit.write_bytes(b'original audit\n')
        replacement = self.root / 'replacement.txt'
        replacement.write_bytes(b'other data\n')
        opening = audit_log._open_append

        def swap(*args, **kwargs):
            os.replace(replacement, self.audit)
            return opening(*args, **kwargs)

        with patch.object(audit_log, '_open_append', side_effect=swap):
            with self.assertRaisesRegex(ValueError, 'changed while opening'):
                audit_log.append_audit(self.data, {'event': 'must refuse'})
        self.assertEqual(self.audit.read_bytes(), b'other data\n')

    def test_hardlink_introduced_before_append_handle_is_verified(self):
        self.audit.write_bytes(b'original audit\n')
        before = self.sentinel.stat()
        opening = audit_log._open_append

        def swap(*args, **kwargs):
            self.audit.unlink()
            os.link(self.sentinel, self.audit)
            return opening(*args, **kwargs)

        with patch.object(audit_log, '_open_append', side_effect=swap):
            with self.assertRaisesRegex(ValueError, 'singly linked'):
                audit_log.append_audit(self.data, {'event': 'must refuse'})
        self.check_sentinel(before)

    def test_concurrent_file_creation_refuses_without_appending(self):
        opening = audit_log._open_append

        def race(*args, **kwargs):
            self.audit.write_bytes(b'other process file\n')
            return opening(*args, **kwargs)

        with patch.object(audit_log, '_open_append', side_effect=race):
            with self.assertRaises(FileExistsError):
                audit_log.append_audit(self.data, {'event': 'must refuse'})
        self.assertEqual(self.audit.read_bytes(), b'other process file\n')


class ReadJobAuditTests(TestCase):
    setUpClass = classmethod(recovery_tests.PluginRecoveryTests.setUpClass.__func__)
    setUp = recovery_tests.PluginRecoveryTests.setUp
    tearDown = recovery_tests.PluginRecoveryTests.tearDown

    def read(self, request_id):
        with patch.object(self.owner.organizer, 'pluginSetting', return_value=False):
            self.owner.enqueue({'action': 'preview_recovery_cleanup', 'request_id': request_id,
                                'params': {'older_than_days': 30}})
            self.owner.tick()
            return self.owner.get_job(request_id)

    def test_write_disabled_read_appends_one_audit_row(self):
        job = self.read('normal-audit')
        self.assertEqual(job['status'], 'done')
        self.assertTrue(job['audit_recorded'])
        rows = [json.loads(row) for row in (self.owner.data / 'audit.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['job_id'], 'normal-audit')

    def test_write_disabled_read_keeps_success_and_warning_when_audit_aliases_fixture(self):
        active = self.owner.data / 'mock-active-profile.ini'
        active.write_bytes(b'untouched profile\r\n')
        audit = self.owner.data / 'audit.jsonl'
        os.link(active, audit)
        before = active.stat()
        job = self.read('unsafe-audit')
        self.assertEqual(job['status'], 'done')
        self.assertTrue(job['result']['saved'])
        self.assertFalse(job['audit_recorded'])
        self.assertFalse(job['result']['audit_recorded'])
        self.assertIn('singly linked', job['result']['audit_error'])
        self.assertEqual(active.read_bytes(), b'untouched profile\r\n')
        self.assertEqual(active.stat().st_ino, before.st_ino)
        self.assertEqual(active.stat().st_mtime_ns, before.st_mtime_ns)

    def test_launch_diagnostics_are_also_refused_for_a_shared_file(self):
        active = self.owner.data / 'mock-game-config.ini'
        active.write_bytes(b'untouched game config\r\n')
        os.link(active, self.owner.data / 'audit.jsonl')
        with self.assertRaisesRegex(ValueError, 'singly linked'):
            self.owner.audit_skse_event({'event': 'synthetic callback'})
        self.assertEqual(active.read_bytes(), b'untouched game config\r\n')
