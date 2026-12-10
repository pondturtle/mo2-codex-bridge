"""Verify recovery accounting through the read-only bridge entry point."""

import os
from pathlib import Path
import stat
from threading import get_ident
from time import monotonic, sleep
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import mcp_server
import test_bridge
from mo2_codex_bridge import recovery_storage
from mo2_codex_bridge.archive_worker import ArchiveVerifier
from mo2_codex_bridge.operations import WRITE_ACTIONS


class RecoveryStorageTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def file(self, relative, raw):
        path = self.ops.data / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return path

    def inspect(self):
        return self.ops.dispatch('recovery_storage', {})

    def test_exact_logical_counts_by_type_without_opening_or_changing_contents(self):
        files = {
            'backups/job-a/removed-mod/subfolder/asset.bin': b'backup',
            'backups/job-a/job.json': b'job',
            'mutation-receipts/job-a.json': b'receipt',
            'nexus-download-intents/intent-a.json': b'intent',
            'setup-backups/previous/component/file.py': b'component',
            'setup-staging/unfinished/file.py': b'temporary',
            'audit.jsonl': b'audit line\n',
            'owner.lock': b'outside category',
        }
        paths = {self.file(name, raw): raw for name, raw in files.items()}
        outside = self.root / 'user-owned.bin'
        outside.write_bytes(b'outside the bridge data folder')
        names_before = set(self.ops.data.rglob('*'))
        with patch.object(Path, 'open', side_effect=AssertionError('Opened file content')):
            result = self.inspect()
        self.assertEqual(set(self.ops.data.rglob('*')), names_before)
        self.assertEqual({path: path.read_bytes() for path in paths}, paths)
        self.assertEqual(outside.read_bytes(), b'outside the bridge data folder')
        expected = {'mod_backups': (2, 9), 'mutation_receipts': (1, 7), 'nexus_tracking': (1, 6),
                    'setup_backups': (1, 9), 'setup_staging': (1, 9), 'audit_log': (1, 11)}
        self.assertEqual(result['size_basis'], 'logical_file_bytes')
        self.assertTrue(result['complete'])
        self.assertEqual(result['status'], 'ok')
        self.assertEqual((result['file_count'], result['known_bytes']), (7, 51))
        self.assertEqual(result['categories'], {
            name: {'file_count': count, 'known_bytes': size, 'complete': True, 'omissions': []}
            for name, (count, size) in expected.items()})

    def test_linked_entries_are_excluded_and_mark_the_report_partial(self):
        self.file('backups/regular/item', b'abc')
        fake_junction = self.file('backups/linked/secret-fixture', b'never visit').parent
        outside = self.root / 'outside-recovery'
        outside.write_bytes(b'hard-linked outside content')
        os.link(outside, self.ops.data / 'backups/linked-file')
        lstat = Path.lstat

        def guarded_lstat(path, *args, **kwargs):
            if path == fake_junction:
                return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
            if path.is_relative_to(fake_junction) or path == outside:
                self.fail('Reached a linked target')
            return lstat(path, *args, **kwargs)

        with patch.object(Path, 'lstat', guarded_lstat):
            report = self.inspect()
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['known_bytes'], 3)
        self.assertEqual(report['categories']['mod_backups'],
                         {'file_count': 1, 'known_bytes': 3, 'complete': False,
                          'omissions': ['linked_or_nonregular_entry']})
        self.assertEqual(outside.read_bytes(), b'hard-linked outside content')

    def test_budget_partial_retains_small_category_and_observed_file_count(self):
        self.file('audit.jsonl', b'status\n')
        for i in range(5):
            self.file(f'backups/item-{i}', b'three')
        with patch.object(recovery_storage, '_ENTRY_LIMIT', 2):
            report = self.inspect()
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['known_bytes'], 17)
        self.assertEqual(report['categories']['mod_backups']['omissions'], ['entry_limit'])
        self.assertEqual(report['categories']['mod_backups']['file_count'], 2)
        self.assertTrue(report['categories']['audit_log']['complete'])

    def test_time_limit_marks_categories_unmeasured_and_uses_no_file_content(self):
        self.file('backups/item', b'value')
        with patch.object(recovery_storage, 'monotonic', side_effect=[0, 3, 3, 3, 3, 3, 3]):
            report = self.inspect()
        self.assertFalse(report['complete'])
        self.assertEqual(report['file_count'], 0)
        self.assertTrue(all(row['omissions'] == ['time_limit'] for row in report['categories'].values()))

    def test_guard_and_disk_contention_defer_and_reject_caller_supplied_paths(self):
        action = 'recovery_storage'
        self.assertIn(action, mcp_server.READ)
        self.assertIn(action, self.ops.dispatch('api_capabilities', {})['read_actions'])
        self.assertNotIn(action, WRITE_ACTIONS)
        with patch.object(self.ops.archive_verifier, 'run', side_effect=AssertionError('Started report')):
            with self.assertRaisesRegex(ValueError, 'takes no parameters'):
                self.ops.dispatch(action, {'path': str(self.root)})
            self.ops.running.add('FixtureTool.exe')
            running = self.inspect()
            self.assertEqual((running['status'], running['reason']), ('deferred', 'game_or_tool_running'))
            self.ops.running.clear()
            self.ops.disk_work.reserve('remove_mod')
            try:
                busy = self.inspect()
                self.assertEqual((busy['status'], busy['reason']), ('deferred', 'disk_work_busy'))
            finally:
                self.ops.disk_work.release()
            for reply in (running, busy):
                self.assertEqual(reply['next_read_only_check'], {'action': action, 'params': {}})

    def test_offloads_directory_work_to_existing_archive_worker(self):
        self.file('backups/backup-a/removed-mod/fixture', b'payload')
        caller = get_ident()
        scans = []
        scandir = os.scandir

        def wait(predicate, milliseconds):
            deadline = monotonic() + min(5, milliseconds / 1000)
            while not predicate() and monotonic() < deadline:
                sleep(0.001)
            return predicate()

        def tracked(path):
            scans.append(get_ident())
            return scandir(path)

        self.ops.archive_verifier = ArchiveVerifier(wait)
        self.addCleanup(self.ops.archive_verifier.close)
        with patch.object(recovery_storage.os, 'scandir', tracked):
            report = self.inspect()
        self.assertTrue(report['complete'])
        self.assertEqual(report['known_bytes'], 7)
        self.assertTrue(scans)
        self.assertNotIn(caller, scans)
        self.assertFalse(self.ops.archive_verifier.worker_active)
