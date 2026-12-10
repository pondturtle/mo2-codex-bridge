"""One traversal per stable conflict scan and invalidation on real file changes."""

from contextlib import contextmanager
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_bridge


class ConflictPagingTests(unittest.TestCase):
    setUp_bridge = test_bridge.BridgeTests.setUp

    def setUp(self):
        self.setUp_bridge()
        self.mod_folder = self.root / 'mods/B'
        self.organizer.ml.active.discard('B')
        self.organizer.getFileOrigins = lambda relative: ['A']
        self.organizer.resolvePath = lambda relative: str(self.root / 'mods/A' / relative)

    def tearDown(self):
        self.ops.conflict_scans.close()
        self.temporary.cleanup()

    def file(self, relative):
        path = self.mod_folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return path

    def scan(self, **params):
        return self.ops.dispatch('mod_conflicts', {'mod': 'B', **params})

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_six_thousand_files_have_one_walk_across_twenty_legacy_pages(self):
        expected = []
        for folder in range(60):
            path = self.mod_folder / f'{folder:03d}'
            path.mkdir()
            for file in range(100):
                name = f'{file:03d}.dds'
                (path / name).touch()
                expected.append(f'{folder:03d}/{name}')

        real_scan = os.scandir
        directories, entries, returned = [], [], []

        @contextmanager
        def count_scan(folder):
            directories.append(Path(folder))
            with real_scan(folder) as listing:
                def counted_entries():
                    for entry in listing:
                        entries.append(1)
                        yield entry

                yield counted_entries()

        offset = 0
        with patch('mo2_codex_bridge.conflict_scan.os.scandir', count_scan):
            for page in range(20):
                result = self.scan(offset=offset)
                self.assertEqual(result['scanned'], 300)
                self.assertEqual(result['next_offset'], (page + 1) * 300 if page < 19 else None)
                returned.extend(row['path'] for row in result['conflicts'])
                offset = result['next_offset']
        self.assertEqual(returned, expected)
        self.assertEqual(directories, [self.mod_folder, *(self.mod_folder / f'{i:03d}' for i in range(60))])
        self.assertEqual(len(entries), 6060)
        self.assertFalse(self.ops.conflict_scans._scans)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_remote_version_notice_preserves_cursor_but_installed_version_invalidates(self):
        for name in ('a.dds', 'b.dds', 'c.dds'):
            self.file(name)
        first = self.scan(max_files=1)
        mod = self.organizer.ml.mods['B']
        mod.newestVersion = lambda: SimpleNamespace(displayString=lambda: 'Available 2.0')
        second = self.scan(max_files=1, scan_id=first['scan_id'], offset=first['next_offset'])
        self.assertEqual(second.get('scan_id'), first['scan_id'], second)
        self.assertEqual([row['path'] for row in second['conflicts']], ['b.dds'])

        mod.version = lambda: SimpleNamespace(displayString=lambda: 'Installed 2.0')
        changed = self.scan(max_files=1, scan_id=first['scan_id'], offset=second['next_offset'])
        self.assertEqual(changed['status'], 'restart_required')
        self.assertNotIn('conflicts', changed)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_nested_addition_with_restored_last_write_time_requires_restart(self):
        self.file('a.dds')
        self.file('nested/b.dds')
        first = self.scan(max_files=1)
        token = first['scan_id']
        nested = self.mod_folder / 'nested'
        before = nested.stat()
        self.file('nested/a.dds')
        os.utime(nested, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertEqual(nested.stat().st_mtime_ns, before.st_mtime_ns)

        changed = self.scan(scan_id=token, offset=first['next_offset'], max_files=1)
        self.assertEqual(changed['status'], 'restart_required')
        self.assertNotIn('conflicts', changed)
        self.assertNotIn('next_offset', changed)
        self.assertFalse(self.ops.conflict_scans._scans)
        restart = self.scan(max_files=1)
        self.assertNotEqual(restart['scan_id'], token)
        second = self.scan(**{k: v for k, v in restart['next_read_only_check']['params'].items() if k != 'mod'})
        self.assertEqual([row['path'] for row in second['conflicts']], ['nested/a.dds'])

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_nested_removal_during_mo2_query_withholds_page(self):
        self.file('a.dds')
        removed = self.file('nested/b.dds')
        self.file('nested/c.dds')
        first = self.scan(max_files=1)

        def origins(name):
            removed.unlink()
            return ['A']

        self.organizer.getFileOrigins = origins
        changed = self.scan(offset=first['next_offset'], max_files=1, scan_id=first['scan_id'])
        self.assertEqual(changed['status'], 'restart_required')
        self.assertNotIn('conflicts', changed)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_root_replacement_invalidates_prior_token(self):
        self.file('a.dds')
        self.file('b.dds')
        first = self.scan(max_files=1)
        self.mod_folder.rename(self.mod_folder.with_name('Displaced'))
        self.file('new.dds')
        result = self.scan(offset=first['next_offset'], max_files=1, scan_id=first['scan_id'])
        self.assertEqual(result['status'], 'restart_required')
        self.assertEqual([row['path'] for row in self.scan()['conflicts']], ['new.dds'])

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_activation_change_cannot_mix_pages(self):
        self.file('a.dds')
        self.file('b.dds')
        first = self.scan(max_files=1)
        self.organizer.ml.active.add('B')
        result = self.scan(offset=first['next_offset'], max_files=1)
        self.assertEqual(result['status'], 'restart_required')
        restart = self.scan(max_files=1)
        self.assertTrue(restart['mod_active'])
        self.assertEqual(restart['conflicts'][0]['relationship'], 'unknown')

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_expired_cursor_closes_its_notification(self):
        self.file('a.dds')
        self.file('b.dds')
        with patch('mo2_codex_bridge.conflict_scan.time.monotonic', return_value=100):
            first = self.scan(max_files=1)
        cursor = next(iter(self.ops.conflict_scans._scans.values()))
        self.assertEqual(cursor.token, first['scan_id'])
        with patch('mo2_codex_bridge.conflict_scan.time.monotonic', return_value=300):
            result = self.scan(offset=first['next_offset'], max_files=1, scan_id=first['scan_id'])
        self.assertEqual(result['status'], 'restart_required')
        self.assertFalse(cursor.watch.current())
        self.assertFalse(self.ops.conflict_scans._scans)

    def test_unsupported_watch_preserves_stateless_offsets(self):
        self.file('a.dds')
        self.file('b.dds')
        with patch('mo2_codex_bridge.conflict_scan._open_watch', return_value=None):
            first = self.scan(max_files=1)
            self.assertEqual(first.get('continuation'), 'stateless_offset')
            check = first['next_read_only_check']
            self.assertEqual(check['action'], 'mod_conflicts')
            self.assertEqual(check['params'], {'mod': 'B', 'max_files': 1, 'offset': 1})
            second = self.ops.dispatch(check['action'], check['params'])
        self.assertNotIn('scan_id', first)
        self.assertFalse(self.ops.conflict_scans._scans)
        self.assertEqual([row['path'] for row in second['conflicts']], ['b.dds'])
