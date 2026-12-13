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
from mo2_codex_bridge.operations import Operations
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
        self.owner.ops = Operations(None, None, self.owner.data, None)
        self.addCleanup(self.owner.ops.archive_verifier.close)
        with patch.object(self.owner.organizer, 'pluginSetting', return_value=False):
            self.owner.enqueue({'action': 'recovery_storage', 'request_id': request_id, 'params': {}})
            self.owner.tick()
            return self.owner.get_job(request_id)

    def test_write_disabled_read_finishes_without_touching_audit(self):
        job = self.read('normal-audit')
        self.assertEqual(job['status'], 'done')
        self.assertNotIn('audit_recorded', job)
        self.assertFalse((self.owner.data / 'audit.jsonl').exists())
        self.assertIn('finished', self.owner.jobs[job['job_id']])
        self.assertTrue(job['result']['complete'])

    def test_write_disabled_read_keeps_incomplete_report_when_audit_aliases_fixture(self):
        active = self.owner.data / 'mock-active-profile.ini'
        active.write_bytes(b'untouched profile\r\n')
        audit = self.owner.data / 'audit.jsonl'
        os.link(active, audit)
        before = active.stat()
        job = self.read('unsafe-audit')
        self.assertEqual(job['status'], 'done')
        self.assertFalse(job['result']['categories']['audit_log']['complete'])
        self.assertNotIn('audit_recorded', job)
        self.assertNotIn('audit_error', job['result'])
        self.assertEqual(active.read_bytes(), b'untouched profile\r\n')
        self.assertEqual(active.stat().st_ino, before.st_ino)
        self.assertEqual(active.stat().st_mtime_ns, before.st_mtime_ns)

    def test_failed_read_still_refuses_a_linked_audit_destination(self):
        active = self.owner.data / 'mock-active-profile.ini'
        active.write_bytes(b'untouched profile\r\n')
        os.link(active, self.owner.data / 'audit.jsonl')
        before = active.stat()
        self.owner.ops = Operations(None, None, self.owner.data, None)
        self.addCleanup(self.owner.ops.archive_verifier.close)
        self.owner.enqueue({'action': 'snapshot', 'params': {'typo': True}, 'request_id': 'invalid-read'})
        self.owner.tick()
        job = self.owner.get_job('invalid-read')
        self.assertEqual(job['status'], 'failed')
        self.assertFalse(job['audit_recorded'])
        self.assertFalse(job['failure']['audit_recorded'])
        self.assertIn('singly linked', job['failure']['audit_error'])
        self.assertEqual(active.read_bytes(), b'untouched profile\r\n')
        self.assertEqual(active.stat().st_ino, before.st_ino)
        self.assertEqual(active.stat().st_mtime_ns, before.st_mtime_ns)

    def test_successful_reads_skip_append_keep_prior_bytes_and_expire(self):
        audit = self.owner.data / 'audit.jsonl'
        audit.write_bytes(b'old log\n')
        with patch.dict(self.owner.audit_job.__func__.__globals__,
                        append_audit=lambda *_: self.fail('successful read attempted to log')):
            self.owner.enqueue({'action': 'installer_state', 'request_id': 'dialog'})
            self.owner.enqueue({'action': 'status', 'request_id': 'queued'})
            self.owner.tick()
        store = self.owner.jobs
        for key in ('dialog', 'queued'):
            self.assertEqual(self.owner.get_job(key)['status'], 'done')
            self.assertIn('finished', store[key])
            self.assertGreater(store[key]['_retained_size'], 0)
        max_finished = max(entry['finished'] for entry in store.cache.values())
        store.clock = lambda: max_finished + store.read_ttl + 1
        store.prune()
        self.assertFalse(store.cache)
        self.assertEqual(audit.read_bytes(), b'old log\n')
        self.assertFalse(store.root.exists())

    def test_retention_rejection_is_audited_once_after_completion(self):
        self.owner.ops.dispatch = lambda *_: {'payload': 'x' * 8192}
        self.owner.enqueue({'action': 'snapshot', 'request_id': 'too-large'})
        store = self.owner.jobs
        store.byte_limit = 2048
        with patch.object(store, 'complete', wraps=store.complete) as complete:
            self.owner.tick()
            complete.assert_called_once()
        job = self.owner.get_job('too-large')
        cached = dict(store['too-large'])
        size = cached.pop('_retained_size')
        self.assertEqual(size, len(json.dumps(cached, ensure_ascii=False, default=str).encode('utf-8')))
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['failure']['error_type'], 'ResultRetentionLimit')
        self.assertFalse(job['failure']['changes_may_have_occurred'])
        row = json.loads((self.owner.data / 'audit.jsonl').read_bytes())
        self.assertEqual(row['failure'], job['failure'])
        self.assertEqual(row['status'], 'failed')

    def test_failed_installer_state_and_changed_installer_are_both_audited(self):
        with patch.object(self.dialogs, 'state', side_effect=ValueError('bad dialog')):
            self.owner.enqueue({'action': 'installer_state', 'request_id': 'read-error'})
        self.owner.enqueue({'action': 'installer_choose', 'request_id': 'choose'})
        rows = [json.loads(row) for row in (self.owner.data / 'audit.jsonl').read_text().splitlines()]
        self.assertEqual([(row['job_id'], row['status']) for row in rows],
                         [('read-error', 'failed'), ('choose', 'done')])
        self.assertTrue(self.owner.get_job('choose')['receipt_recorded'])

    def test_launch_diagnostics_are_also_refused_for_a_shared_file(self):
        active = self.owner.data / 'mock-game-config.ini'
        active.write_bytes(b'untouched game config\r\n')
        os.link(active, self.owner.data / 'audit.jsonl')
        with self.assertRaisesRegex(ValueError, 'singly linked'):
            self.owner.audit_skse_event({'event': 'synthetic callback'})
        self.assertEqual(active.read_bytes(), b'untouched game config\r\n')
