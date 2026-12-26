"""Disposable conflict scans with measured directory and revision costs."""

from pathlib import Path
from types import SimpleNamespace
import os
import unittest
from unittest.mock import Mock, patch

import test_conflict_paging


class FixtureInventory:
    def __init__(self, directories):
        self.directories = directories
        self.opened = []
        self.consumed = 0
        self.names_read = 0
        self.active = 0
        self.peak_active = 0

    def open(self, path):
        folder = Path(path)
        self.opened.append(folder)
        if folder not in self.directories:
            raise FileNotFoundError(2, 'Fixture folder was removed', str(folder))
        return FixtureListing(self, folder)

    def _entries(self, folder):
        for name, directory in self.directories[folder]():
            self.consumed += 1
            yield FixtureEntry(self, name, directory)


class FixtureListing:
    def __init__(self, inventory, folder):
        self._inventory = inventory
        self._entries = inventory._entries(folder)

    def __enter__(self):
        self._inventory.active += 1
        self._inventory.peak_active = max(self._inventory.peak_active, self._inventory.active)
        return self

    def __exit__(self, *_error):
        self._inventory.active -= 1
        self._entries.close()

    def __iter__(self):
        return self

    def __next__(self):
        return next(self._entries)


class FixtureEntry:
    def __init__(self, inventory, name, directory):
        self._inventory, self._name, self._directory = inventory, name, directory

    @property
    def name(self):
        self._inventory.names_read += 1
        return self._name

    def is_dir(self):
        return self._directory


class ConflictEfficiencyTests(unittest.TestCase):
    setUp_bridge = test_conflict_paging.ConflictPagingTests.setUp_bridge
    setUp = test_conflict_paging.ConflictPagingTests.setUp
    tearDown = test_conflict_paging.ConflictPagingTests.tearDown
    file = test_conflict_paging.ConflictPagingTests.file
    scan = test_conflict_paging.ConflictPagingTests.scan

    def test_large_directory_consumes_only_budget_plus_one_entry(self):
        inventory = FixtureInventory({
            self.mod_folder: lambda: ((f'{i:06d}.dds', False) for i in range(60_000)),
        })
        with patch('mo2_codex_bridge.conflict_scan.os.scandir', inventory.open):
            limited = self.scan(max_files=1)
        self.assertEqual(limited['status'], 'scan_limit_reached')
        self.assertEqual(limited['reason'], 'conflict_scan_entry_limit')
        self.assertEqual(limited['conflicts'], [])
        self.assertIsNone(limited['next_offset'])
        self.assertNotIn('scan_id', limited)
        self.assertNotIn('next_read_only_check', limited)
        measured = (inventory.consumed, inventory.names_read, inventory.peak_active, inventory.active)
        self.assertEqual(measured, (24_001, 24_000, 1, 0))

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_entry_budget_across_directories_preserves_completed_prefix(self):
        self.file('a.dds')
        self.file('b.dds')
        self.file('later/00000.dds')

        for total in (23_999, 24_000, 24_001):
            with self.subTest(total=total):
                later = self.mod_folder / 'later'
                inventory = FixtureInventory({
                    self.mod_folder: lambda: iter([('later', True), ('b.dds', False), ('a.dds', False)]),
                    later: lambda: ((f'{i:05d}.dds', False) for i in range(total - 3)),
                })
                with patch('mo2_codex_bridge.conflict_scan.os.scandir', inventory.open):
                    first = self.scan(max_files=1)
                    second = self.scan(scan_id=first['scan_id'], offset=first['next_offset'], max_files=1)
                self.assertEqual([row['path'] for row in first['conflicts']], ['a.dds'])
                self.assertEqual([row['path'] for row in second['conflicts']], ['b.dds'])
                self.assertEqual(inventory.opened, [self.mod_folder, later])
                self.assertEqual((inventory.consumed, inventory.peak_active, inventory.active), (total, 1, 0))
                if total <= 24_000:
                    self.assertEqual(second.get('scan_id'), first['scan_id'])
                    self.assertEqual(second['next_offset'], 2)
                    self.assertEqual(inventory.names_read, total)
                else:
                    self.assertEqual(second.get('status'), 'scan_limit_reached')
                    self.assertEqual(second['reason'], 'conflict_scan_entry_limit')
                    self.assertIsNone(second['next_offset'])
                    self.assertNotIn('scan_id', second)
                    self.assertNotIn('next_read_only_check', second)
                    self.assertNotIn(first['scan_id'], self.ops.conflict_scans._scans)
                    self.assertEqual(inventory.names_read, total - 1)

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_order_links_missing_directories_and_closed_iterators(self):
        base = self.mod_folder
        for relative in ('z.dds', 'a.dds', 'a/nested/child.dds', 'a/file.dds', 'z/other.dds'):
            self.file(relative)
        redirect = base / 'redirect'
        redirect.mkdir()
        missing = base / 'lost'
        nested = base / 'a/nested'
        inventory = FixtureInventory({
            base: lambda: iter([('z.dds', False), ('z', True), ('meta.ini', False), ('lost', True),
                                ('redirect', True), ('a.mohidden', False), ('a.dds', False), ('a', True)]),
            base / 'a': lambda: iter([('nested', True), ('file.dds', False)]),
            nested: lambda: iter([('child.dds', False)]),
            base / 'z': lambda: iter([('other.dds', False)]),
        })
        native_is_junction = Path.is_junction
        native_origins = self.organizer.getFileOrigins

        def loaded_origins(relative):
            self.assertEqual(inventory.active, 0)
            return native_origins(relative)

        self.organizer.getFileOrigins = loaded_origins
        parameters = {'mod': 'B', 'max_files': 1}
        returned = []
        with (patch('mo2_codex_bridge.conflict_scan.os.scandir', inventory.open),
              patch.object(Path, 'is_junction', lambda path: path == redirect or native_is_junction(path))):
            while parameters:
                page = self.ops.dispatch('mod_conflicts', parameters)
                self.assertEqual(inventory.active, 0)
                returned.extend(row['path'] for row in page['conflicts'])
                parameters = page.get('next_read_only_check', {}).get('params')
        self.assertEqual(returned, ['a.dds', 'z.dds', 'a/file.dds', 'a/nested/child.dds', 'z/other.dds'])
        self.assertEqual(inventory.opened, [base, base / 'a', nested, missing, base / 'z'])
        self.assertEqual(inventory.peak_active, 1)
        self.assertEqual(page['uninspected'], [
            {'path': 'redirect', 'kind': 'directory', 'reason': 'Linked directory was skipped'},
            {'path': 'lost', 'kind': 'directory', 'reason': 'Directory could not be enumerated'},
        ])

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_deep_continuation_does_not_keep_directory_handles_open(self):
        self.file('root.dds')
        child = '/'.join(['d'] * 32 + ['leaf.dds'])
        self.file(child)
        folder = self.mod_folder / 'd'
        mapping = {self.mod_folder: lambda: iter([('root.dds', False), ('d', True)])}
        for _ in range(31):
            mapping[folder] = lambda: iter([('d', True)])
            folder /= 'd'
        mapping[folder] = lambda: iter([('leaf.dds', False)])
        inventory = FixtureInventory(mapping)
        with patch('mo2_codex_bridge.conflict_scan.os.scandir', inventory.open):
            first = self.scan(max_files=1)
            self.assertEqual(inventory.active, 0)
            second = self.scan(scan_id=first['scan_id'], offset=first['next_offset'], max_files=1)
        self.assertEqual([row['path'] for row in first['conflicts']], ['root.dds'])
        self.assertEqual([row['path'] for row in second['conflicts']], [child])
        self.assertEqual(inventory.opened, list(mapping))
        self.assertEqual((inventory.peak_active, inventory.active), (1, 0))

    @unittest.skipUnless(os.name == 'nt', 'Windows subtree change evidence')
    def test_conflict_revisions_omit_only_remote_notices_and_preserve_both_checks(self):
        self.file('a.dds')
        self.file('b.dds')
        (self.root / 'mods/A/a.dds').touch()
        (self.root / 'mods/A/b.dds').touch()
        from test_conflict_reporting import confirm_loose
        confirm_loose(self.organizer, self.root / 'mods/A', ['a.dds', 'b.dds'], ['A'])
        lookups = []
        for mod in self.organizer.ml.mods.values():
            lookup = Mock(wraps=mod.newestVersion)
            mod.newestVersion = lookup
            lookups.append(lookup)

        snapshot = self.ops.dispatch('snapshot', {})
        self.assertTrue(all('latest_known_version' in row for row in snapshot['mods']))
        self.assertGreater(len(lookups), 0)
        self.assertTrue(all(lookup.call_count == 1 for lookup in lookups))
        for lookup in lookups:
            lookup.reset_mock()

        first = self.scan(max_files=1)
        cursor = next(iter(self.ops.conflict_scans._scans.values()))
        self.assertEqual(cursor.scope, snapshot['revision'])
        self.assertEqual(first['conflicts'][0]['current_winner'], 'A')
        self.assertEqual(first['conflicts'][0]['relationship'], 'inactive_overlap')
        self.assertEqual(first['conflicts'][0]['winning_physical_path'], str(self.root / 'mods/A/a.dds'))

        def changed_origins(relative):
            mod = self.organizer.ml.mods['B']
            mod.version = lambda: SimpleNamespace(displayString=lambda: 'Installed 2.0')
            return ['A']

        self.organizer.getFileOrigins = changed_origins
        second = self.scan(scan_id=first['scan_id'], offset=first['next_offset'], max_files=1)
        self.assertEqual(second['status'], 'restart_required')
        self.assertNotIn('conflicts', second)
        self.assertFalse(any(lookup.called for lookup in lookups),
                         f'Conflict revision made {sum(lookup.call_count for lookup in lookups)} notice lookups')
        changed = self.ops.dispatch('snapshot', {})
        self.assertNotEqual(changed['revision'], snapshot['revision'])
        self.assertTrue(all(lookup.call_count == 1 for lookup in lookups))
