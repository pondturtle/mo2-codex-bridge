"""Independent and bounded conflict scan continuations."""

import os
import unittest
from unittest.mock import patch

import test_conflict_paging


class ConflictContinuationTests(unittest.TestCase):
    setUp_bridge = test_conflict_paging.ConflictPagingTests.setUp_bridge
    setUp = test_conflict_paging.ConflictPagingTests.setUp
    tearDown = test_conflict_paging.ConflictPagingTests.tearDown
    file = test_conflict_paging.ConflictPagingTests.file
    scan = test_conflict_paging.ConflictPagingTests.scan

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_same_mod_tokens_and_legacy_cursor_continue_independently(self):
        for name in ('a.dds', 'b.dds', 'c.dds', 'd.dds'):
            self.file(name)
        with patch('mo2_codex_bridge.conflict_scan.os.scandir', wraps=os.scandir) as scans:
            first = self.scan(max_files=1)
            other = self.scan(max_files=2)
            self.assertNotEqual(first['scan_id'], other['scan_id'])
            first_page_two = self.scan(scan_id=first['scan_id'], offset=first['next_offset'], max_files=1)
            self.assertEqual(first_page_two.get('scan_id'), first['scan_id'])
            legacy_page_two = self.scan(offset=other['next_offset'], max_files=1)
            first_page_three = self.scan(scan_id=first['scan_id'], offset=first_page_two['next_offset'], max_files=1)
        self.assertEqual(legacy_page_two.get('scan_id'), other['scan_id'])
        self.assertEqual(first_page_three.get('scan_id'), first['scan_id'])
        self.assertEqual([row['path'] for row in first_page_two['conflicts']], ['b.dds'])
        self.assertEqual([row['path'] for row in legacy_page_two['conflicts']], ['c.dds'])
        self.assertEqual([row['path'] for row in first_page_three['conflicts']], ['c.dds'])
        self.assertEqual(scans.call_count, 2)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_capacity_retires_oldest_same_mod_cursor_only(self):
        self.file('a.dds')
        self.file('b.dds')
        keep = self.scan(max_files=1)['scan_id']
        oldest = next(iter(self.ops.conflict_scans._scans.values()))
        following = [self.scan(max_files=1)['scan_id'] for _ in range(4)]
        self.assertEqual(len(self.ops.conflict_scans._scans), 4)
        self.assertFalse(oldest.watch.current())
        unavailable = self.scan(scan_id=keep, offset=1, max_files=1)
        self.assertEqual(unavailable['status'], 'restart_required')
        for token in following:
            continued = self.scan(scan_id=token, offset=1, max_files=1)
            self.assertEqual([row['path'] for row in continued['conflicts']], ['b.dds'])
        self.assertFalse(self.ops.conflict_scans._scans)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_new_same_mod_cursor_outlives_expired_one(self):
        self.file('a.dds')
        self.file('b.dds')
        with patch('mo2_codex_bridge.conflict_scan.time.monotonic', return_value=100):
            first = self.scan(max_files=1)['scan_id']
        with patch('mo2_codex_bridge.conflict_scan.time.monotonic', return_value=240):
            second = self.scan(max_files=1)['scan_id']
        with patch('mo2_codex_bridge.conflict_scan.time.monotonic', return_value=300):
            unavailable = self.scan(scan_id=first, offset=1, max_files=1)
            kept = self.scan(scan_id=second, offset=1, max_files=1)
        self.assertEqual(unavailable['status'], 'restart_required')
        self.assertEqual([row['path'] for row in kept['conflicts']], ['b.dds'])

