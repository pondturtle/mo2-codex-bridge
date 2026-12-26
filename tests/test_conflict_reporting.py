"""Read-only conflict reports with a fake MO2 index and disposable files."""

from contextlib import nullcontext
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_bridge


def confirm_loose(organizer, root, paths, origins):
    """Provide explicit index metadata independently of the files being verified."""
    members = [SimpleNamespace(filePath=str(root / name), origins=origins, archive='') for name in paths]
    organizer.findFileInfos = lambda folder, accept: [row for row in members if accept(row)]


class ConflictReportingTests(unittest.TestCase):
    setUp_bridge = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def setUp(self):
        self.setUp_bridge()
        self.mod_folder = self.root / 'mods/B'
        self.relative = 'textures/overlap.dds'

    def file(self, relative):
        path = self.mod_folder / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b'disposable fixture')
        return path

    def index(self, origins, folder=None):
        self.organizer.getFileOrigins = lambda relative: origins
        self.organizer.resolvePath = lambda relative: '' if folder is None else str(folder / relative)

    def competing_file(self):
        rival = self.root / 'mods/A' / self.relative
        rival.parent.mkdir(parents=True, exist_ok=True)
        rival.write_bytes(b'other fixture bytes')

    def scan(self, **params):
        return self.ops.dispatch('mod_conflicts', {'mod': 'B', **params})

    def test_inactive_file_overlaps_even_one_live_provider(self):
        source = self.file(self.relative)
        self.competing_file()
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')
        confirm_loose(self.organizer, self.root / 'mods/A', [self.relative], ['A'])
        before = self.ops.snapshot()
        result = self.scan()
        row, = result['conflicts']
        self.assertFalse(result['mod_active'])
        self.assertEqual(row['relationship'], 'inactive_overlap')
        self.assertEqual(row['other_providers'], ['A'])
        self.assertEqual(row['current_winner'], 'A')
        self.assertFalse(row['inspected_mod_in_origins'])
        self.assertEqual(row['winning_physical_path'], str(self.root / 'mods/A' / self.relative))
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(source.read_bytes(), b'disposable fixture')

    def test_inactive_overlap_keeps_distinct_providers_and_raw_index_order(self):
        self.file(self.relative)
        self.competing_file()
        self.organizer.ml.active.discard('B')
        self.index(['A', 'Data', 'A'], self.root / 'mods/A')
        row, = self.scan()['conflicts']
        self.assertEqual(row['origins_in_priority_order'], ['A', 'Data', 'A'])
        self.assertEqual(row['other_providers'], ['A', 'Data'])
        self.assertEqual(row['current_winner'], 'A')
        self.assertEqual(row['relationship'], 'inactive_overlap')

    def test_inactive_file_with_no_provider_has_no_overlap(self):
        self.file(self.relative)
        self.organizer.ml.active.discard('B')
        self.index([])
        result = self.scan()
        self.assertEqual(result['conflicts'], [])
        self.assertEqual(result['uninspected'], [])
        self.assertEqual(result['scanned'], 1)

    def test_active_winner_and_overridden_subject(self):
        self.file(self.relative)
        self.competing_file()
        self.organizer.ml.active.add('B')
        for origins, provider, relationship in ((['B', 'A'], 'B', 'wins'), (['A', 'B'], 'A', 'loses')):
            with self.subTest(relationship=relationship):
                self.index(origins, self.root / 'mods' / provider)
                result = self.scan()
                row, = result['conflicts']
                self.assertTrue(result['mod_active'])
                self.assertEqual(row['relationship'], relationship)
                self.assertEqual(row['current_winner'], provider)
                self.assertTrue(row['inspected_mod_in_origins'])
                self.assertEqual(row['other_providers'], ['A'])

    def test_repeated_subject_origin_is_not_a_competing_mod(self):
        self.file(self.relative)
        self.organizer.ml.active.add('B')
        self.index(['B', 'B'], self.mod_folder)
        self.assertEqual(self.scan()['conflicts'], [])

    def test_active_mod_absent_from_the_index_remains_unknown(self):
        self.file(self.relative)
        self.competing_file()
        self.organizer.ml.active.add('B')
        self.index(['A'], self.root / 'mods/A')
        row, = self.scan()['conflicts']
        self.assertEqual(row['relationship'], 'unknown')
        self.assertEqual(row['current_winner'], 'A')
        self.assertFalse(row['inspected_mod_in_origins'])
        self.assertIn('disagree', row['reason'])

    def test_inactive_mod_still_in_index_remains_unknown(self):
        self.file(self.relative)
        self.organizer.ml.active.discard('B')
        self.index(['B'], self.mod_folder)
        row, = self.scan()['conflicts']
        self.assertTrue(row['inspected_mod_in_origins'])
        self.assertEqual(row['relationship'], 'unknown')
        self.assertIsNone(row['current_winner'])

    def test_conflicting_origin_and_reported_path_do_not_claim_a_winner(self):
        self.file(self.relative)
        self.organizer.ml.active.add('B')
        self.index(['B', 'A'], self.root / 'mods/A')
        row, = self.scan()['conflicts']
        self.assertEqual(row['relationship'], 'unknown')
        self.assertIsNone(row['current_winner'])
        self.assertEqual(row['origins_in_priority_order'], ['B', 'A'])
        self.assertIsNone(row['winning_physical_path'])
        self.assertEqual(row['winner_evidence'], 'unknown')

    def test_archive_origin_can_win_without_a_loose_file(self):
        self.file(self.relative)
        self.organizer.ml.active.add('B')
        game_data = self.root / 'game/Data'
        game = self.organizer.managedGame()
        game.dataDirectory = lambda: SimpleNamespace(absolutePath=lambda: str(game_data))
        self.organizer.managedGame = lambda: game
        self.index(['Data', 'B'], game_data)
        game_data.mkdir(parents=True, exist_ok=True)
        def find(directory, accept):
            self.assertEqual(directory, 'textures')
            info = SimpleNamespace(filePath=str(game_data / self.relative), archive='Assets.bsa', origins=['Data', 'B'])
            return [info] if accept(info) else []
        self.organizer.findFileInfos = find
        self.assertFalse((game_data / self.relative).exists())
        row, = self.scan()['conflicts']
        self.assertEqual(row['current_winner'], 'Data')
        self.assertEqual(row['archive'], 'Assets.bsa')
        self.assertEqual(row['winner_evidence'], 'indexed_archive')
        self.assertIsNone(row['winning_physical_path'])
        self.assertEqual(row['relationship'], 'loses')

    def test_overwrite_subject_is_current_without_an_activation_checkbox(self):
        self.file(self.relative)
        mod = self.organizer.ml.getMod('B')
        self.organizer.ml.active.discard('B')
        mod.isOverwrite = lambda: True
        self.organizer.overwritePath = lambda: str(self.mod_folder)
        self.index(['Overwrite', 'A'], self.mod_folder)
        self.organizer.ml.getMod = lambda name: mod if name == 'Overwrite' else None
        reply = self.ops.dispatch('mod_conflicts', {'mod': 'Overwrite'})
        self.assertTrue(reply['mod_active'])
        row, = reply['conflicts']
        self.assertEqual(row['relationship'], 'wins')

    def test_foreign_mod_does_not_claim_unindexed_files_from_shared_data_root(self):
        self.file(self.relative)
        self.organizer.ml.getMod('B').isForeign = lambda: True
        self.organizer.ml.active.discard('B')
        self.index(['Data', 'A'], self.root / 'game/Data')
        result = self.scan()
        self.assertTrue(result['mod_active'])
        self.assertEqual(result['conflicts'], [])

    def test_long_basename_is_queried_by_both_read_actions(self):
        relative = 'textures/' + 't' * 147 + '.dds'
        self.file(relative)
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')
        direct = self.ops.dispatch('file_conflict', {'path': relative.replace('/', '\\')})
        self.assertEqual(direct['path'], relative)
        self.assertEqual(direct['origins_in_priority_order'], ['A'])
        result = self.scan()
        row, = result['conflicts']
        self.assertEqual(row['path'], relative)
        self.assertEqual(result['uninspected'], [])

    def test_unavailable_row_does_not_break_pagination_or_count_twice(self):
        long_name = 'c' * 147 + '.dds'
        for name in ('a.dds', 'b.dds', long_name, 'd.dds', 'meta.ini', 'x.dds.mohidden'):
            self.file(name)
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')

        def origins(name):
            if name == 'b.dds':
                raise OSError('Disposable MO2 lookup failure')
            return ['A']

        self.organizer.getFileOrigins = origins
        first = self.scan(max_files=3)
        self.assertEqual([row['path'] for row in first['conflicts']], ['a.dds', long_name])
        self.assertEqual([row['path'] for row in first['uninspected']], ['b.dds'])
        self.assertEqual((first['scanned'], first['next_offset']), (3, 3))
        final = self.scan(offset=first['next_offset'], max_files=3)
        self.assertEqual([row['path'] for row in final['conflicts']], ['d.dds'])
        self.assertEqual(final['uninspected'], [])
        self.assertEqual((final['scanned'], final['next_offset']), (1, None))

    def test_unsafe_discovered_file_is_reported_without_a_vfs_lookup(self):
        linked_fixture = self.file('a-link.dds')
        self.file('b.dds')
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')
        calls = []

        def origins(name):
            calls.append(name)
            return ['A']

        self.organizer.getFileOrigins = origins
        real = Path.lstat

        def linked(path):
            if path == linked_fixture:
                return SimpleNamespace(st_mode=0o120777, st_file_attributes=0x400)
            return real(path)

        with patch.object(Path, 'lstat', linked):
            result = self.scan()
        self.assertEqual(calls, ['b.dds'])
        self.assertEqual([row['path'] for row in result['uninspected']], ['a-link.dds'])
        self.assertEqual((result['scanned'], result['next_offset']), (2, None))

    def test_file_that_disappeared_from_the_mod_is_not_reported_as_overlap(self):
        self.file('b.dds')
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')
        names = ('a-vanished.dds', 'b.dds')
        directory_listing = (SimpleNamespace(name=name, is_dir=lambda: False) for name in names)
        with patch('mo2_codex_bridge.conflict_scan.os.scandir', return_value=nullcontext(directory_listing)):
            result = self.scan()
        self.assertEqual([row['path'] for row in result['uninspected']], ['a-vanished.dds'])
        self.assertEqual([row['path'] for row in result['conflicts']], ['b.dds'])
        self.assertEqual(result['scanned'], 2)

    def test_non_ascii_names_that_differ_under_windows_are_distinct_providers(self):
        self.file(self.relative)
        self.organizer.ml.active.discard('B')
        self.index(['Straße', 'Strasse'], self.root / 'mods/Strasse')
        row, = self.scan()['conflicts']
        self.assertEqual(row['other_providers'], ['Straße', 'Strasse'])
        self.assertEqual(row['relationship'], 'unknown')
        self.assertIsNone(row['current_winner'])
        self.assertIn('reported path', row['reason'])

    def test_missing_mod_root_is_reported_as_uninspected(self):
        self.organizer.ml.getMod('B').absolutePath = lambda: str(self.mod_folder / 'missing')
        result = self.scan()
        self.assertEqual((result['scanned'], result['next_offset']), (0, None))
        row, = result['uninspected']
        self.assertEqual((row['path'], row['kind']), ('.', 'directory'))
        self.assertIn('could not be enumerated', row['reason'])

    def test_unavailable_directory_preserves_pagination_of_reachable_files(self):
        self.file('a.dds')
        self.file('z/third.dds')
        self.file('z/fourth.dds')
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')

        unavailable = self.mod_folder / 'bad'
        unavailable.mkdir()
        real_scan = os.scandir

        def scan_directory(folder):
            if Path(folder) == unavailable:
                raise PermissionError(13, 'fixture directory cannot be opened', unavailable)
            return real_scan(folder)

        with patch('mo2_codex_bridge.conflict_scan.os.scandir', side_effect=scan_directory):
            first = self.scan(max_files=2)
            final = self.scan(offset=first['next_offset'], max_files=2)
        self.assertEqual((first['scanned'], first['next_offset']), (2, 2))
        self.assertEqual([row['path'] for row in first['conflicts']], ['a.dds', 'z/fourth.dds'])
        self.assertEqual([row['path'] for row in final['conflicts']], ['z/third.dds'])
        self.assertEqual([(row['path'], row['kind']) for row in first['uninspected']],
                         [('bad', 'directory')])

    def test_skipped_junction_is_reported_and_never_visited(self):
        self.file('a.dds')
        linked = self.mod_folder / 'linked'
        self.file('linked/unsupported.dds')
        self.organizer.ml.active.discard('B')
        self.index(['A'], self.root / 'mods/A')
        original = Path.is_junction

        def is_junction(path):
            return path == linked or original(path)

        with patch.object(Path, 'is_junction', is_junction):
            result = self.scan()
        self.assertEqual([row['path'] for row in result['conflicts']], ['a.dds'])
        row, = result['uninspected']
        self.assertEqual((row['path'], row['kind']), ('linked', 'directory'))
        self.assertIn('Linked directory', row['reason'])
