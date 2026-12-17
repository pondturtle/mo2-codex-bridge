"""Verify page-local provider reuse without reusing file winners or stale evidence."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_conflict_paging


class ConflictProviderCostTests(unittest.TestCase):
    setUp_bridge = test_conflict_paging.ConflictPagingTests.setUp_bridge
    setUp = test_conflict_paging.ConflictPagingTests.setUp
    tearDown = test_conflict_paging.ConflictPagingTests.tearDown
    file = test_conflict_paging.ConflictPagingTests.file
    scan = test_conflict_paging.ConflictPagingTests.scan

    def test_same_provider_is_resolved_twice_per_page_but_vfs_is_read_per_file(self):
        names = [f'{i:03}.dds' for i in range(129)]
        for name in names:
            self.file(name)
            (self.root / 'mods/A' / name).touch()
        fallback = self.organizer.resolvePath
        get_origins = Mock(wraps=self.organizer.getFileOrigins)
        resolve_path = Mock(side_effect=lambda path: fallback('wrong.dds' if path == names[1] else path))
        get_mod = self.organizer.ml.getMod

        with (patch.object(self.organizer.ml, 'getMod', wraps=get_mod) as lookup,
              patch.object(self.organizer, 'getFileOrigins', get_origins),
              patch.object(self.organizer, 'resolvePath', resolve_path)):
            first = self.scan(max_files=64)
            self.assertEqual(self.provider_lookups(lookup), 4)
            self.assertEqual(get_origins.call_count, 64)
            self.assertEqual(resolve_path.call_count, 64)
            self.assertEqual(first['conflicts'][0]['current_winner'], 'A')
            self.assertIsNone(first['conflicts'][1]['current_winner'])
            self.assertEqual(first['conflicts'][1]['relationship'], 'unknown')
            self.assertTrue(all(row['current_winner'] == 'A' for row in first['conflicts'][2:]))

            later = self.scan(offset=64, scan_id=first.get('scan_id'), max_files=64)
            self.assertEqual(self.provider_lookups(lookup), 8)
            self.assertEqual(get_origins.call_count, 128)
            self.assertEqual(resolve_path.call_count, 128)
            self.assertEqual([row['path'] for row in later['conflicts']], names[64:128])

            tail = self.scan(offset=128, scan_id=later.get('scan_id'), max_files=64)
            self.assertEqual([row['path'] for row in tail['conflicts']], names[128:])
            self.assertEqual(self.provider_lookups(lookup), 11)

    @staticmethod
    def provider_lookups(lookup):
        return sum(call.args == ('A',) for call in lookup.call_args_list)

    def test_changed_fallback_root_withholds_page_and_retires_cursor(self):
        for name in ('a.dds', 'b.dds', 'c.dds', 'd.dds'):
            self.file(name)
        base = self.root / 'Data'
        changed = self.root / 'Other Data'
        for folder in (base, changed):
            folder.mkdir(exist_ok=True)
            for name in ('a.dds', 'b.dds', 'c.dds', 'd.dds'):
                (folder / name).touch()
        self.organizer.getFileOrigins = lambda relative: ['Data']
        game = self.organizer.managedGame()
        game.dataDirectory = lambda: SimpleNamespace(absolutePath=lambda: str(base))
        self.organizer.managedGame = lambda: game
        self.organizer.resolvePath = lambda relative: str(base / relative)
        first = self.scan(max_files=1)
        self.assertEqual(first['conflicts'][0]['current_winner'], 'Data')

        def resolve(relative):
            if relative == 'c.dds':
                game.dataDirectory = lambda: SimpleNamespace(absolutePath=lambda: str(changed))
            return str(base / relative)

        self.organizer.resolvePath = resolve
        report = self.scan(offset=1, scan_id=first.get('scan_id'), max_files=2)
        self.assertEqual(report['status'], 'restart_required')
        self.assertNotIn('conflicts', report)
        self.assertFalse(self.ops.conflict_scans._scans)
        self.organizer.resolvePath = lambda relative: str(changed / relative)
        self.assertEqual(self.scan(max_files=1)['conflicts'][0]['current_winner'], 'Data')

