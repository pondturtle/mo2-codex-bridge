"""Independent physical paths, MO2 index facts and bounded archive lookup."""
from pathlib import Path
import stat
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_conflict_reporting


class ConflictAccuracyTests(unittest.TestCase):
    setUp_bridge = test_conflict_reporting.ConflictReportingTests.setUp_bridge
    setUp = test_conflict_reporting.ConflictReportingTests.setUp
    tearDown = test_conflict_reporting.ConflictReportingTests.tearDown
    file = test_conflict_reporting.ConflictReportingTests.file
    index = test_conflict_reporting.ConflictReportingTests.index
    scan = test_conflict_reporting.ConflictReportingTests.scan

    def direct(self):
        return self.ops.dispatch('file_conflict', {'path': self.relative})

    def pair(self, expected, winner=None):
        exact = self.direct()
        page = self.scan()
        self.assertIn('conflicts', page, page)
        self.assertEqual(page['uninspected'], [])
        row, = page['conflicts']
        for field in ('current_winner', 'winner_evidence', 'winning_physical_path',
                      'archive', 'origins_in_priority_order'):
            self.assertEqual(row.get(field), exact.get(field), field)
        self.assertEqual(row['current_winner'], winner)
        if expected != 'loose':
            self.assertIsNone(row['winning_physical_path'])
        self.assertEqual(row.get('winner_evidence'), expected)
        if expected != 'indexed_archive':
            self.assertNotIn('archive', row)
        if winner is None:
            self.assertEqual(row['relationship'], 'unknown')
        return row

    def competing(self):
        self.file(self.relative)
        self.index(['A', 'B'], self.root / 'mods/A')
        return self.root / 'mods/A' / self.relative

    def file_infos(self, rows):
        def query(directory, accept):
            return [row for row in rows if accept(row)]
        self.organizer.findFileInfos = Mock(side_effect=query)
        return self.organizer.findFileInfos

    def test_loose_then_vanished_rival_never_guessed_as_archive(self):
        path = self.competing()
        path.parent.mkdir()
        path.touch()
        # Prove the index identifies the same path as loose. A new physical
        # file alone no longer establishes this after an archive was indexed.
        entries = [SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='')]
        infos = self.file_infos(entries)
        row = self.pair('loose', 'A')
        self.assertEqual(Path(row['winning_physical_path']), path)
        self.assertEqual(infos.call_count, 2)
        entries.clear()
        path.unlink()
        row = self.pair('unknown')
        self.assertEqual(row['origins_in_priority_order'], ['A', 'B'])
        self.assertIn('missing', row['reason'])

    def test_linked_or_inaccessible_rival_never_scanned_as_archive(self):
        path = self.competing()
        path.parent.mkdir()
        path.touch()
        infos = self.file_infos([SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='a.bsa')])
        lstat = Path.lstat
        for suspect in (path.parent, path):
            for fault in ('link', 'permission'):
                def observe(item, *args, **kwargs):
                    if item == suspect:
                        if fault == 'permission':
                            raise PermissionError()
                        regular = stat.S_IFDIR if item == path.parent else stat.S_IFREG
                        return SimpleNamespace(st_mode=regular, st_file_attributes=0x400)
                    if item.is_relative_to(suspect):
                        self.fail('Provider check crossed an unverified directory')
                    return lstat(item, *args, **kwargs)

                with self.subTest(suspect=suspect, fault=fault), patch.object(Path, 'lstat', observe):
                    self.pair('unknown')
        infos.assert_not_called()

    def test_archive_requires_exact_matching_unique_member_and_valid_archive_name(self):
        path = self.competing()
        entry = dict(filePath=str(path), origins=['A', 'B'], archive='assets.bsa')
        info = SimpleNamespace(**entry)
        self.file_infos([info])
        self.assertEqual(self.pair('indexed_archive', 'A')['archive'], 'assets.bsa')
        for change in ({'filePath': str(self.mod_folder / self.relative)},
                       {'origins': ['B', 'A']}, {'origins': ['A']}, {'archive': ''},
                       {'archive': '../assets.bsa'}, {'filePath': str(path.with_name('other.dds'))}):
            with self.subTest(change=change):
                self.file_infos([SimpleNamespace(**{**entry, **change})])
                self.pair('unknown')
        self.file_infos([info, info])
        self.pair('unknown')
        self.organizer.findFileInfos = Mock(side_effect=RuntimeError('index unavailable'))
        self.pair('unknown')

    def test_relative_resolution_never_confirms_an_absolute_winner(self):
        self.competing()
        self.organizer.resolvePath = lambda name: name
        self.pair('unknown')

    def test_excessive_archive_alternatives_discard_even_an_earlier_match(self):
        path = self.competing()
        self.file_infos([SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='a.bsa'),
                         SimpleNamespace(filePath='other.dds', origins=['A'] * 1024, archive='b.bsa')])
        self.pair('unknown')

    def test_indexed_archive_query_is_grouped_per_page_and_rechecked_next_time(self):
        paths = ['textures/a.dds', 'textures/b.dds', 'textures/c.dds']
        rival = self.root / 'mods/A'
        for name in paths:
            self.file(name)
        self.index(['A', 'B'], rival)
        members = [SimpleNamespace(filePath=str(rival / name), origins=['A', 'B'], archive='a.bsa')
                   for name in paths]
        infos = self.file_infos(members)
        first = self.scan(max_files=2)
        self.assertEqual([r['archive'] for r in first['conflicts']], ['a.bsa', 'a.bsa'])
        self.assertEqual(infos.call_count, 1)
        self.assertEqual(infos.call_args.args[0], 'textures')
        members.clear()
        second = self.scan(offset=2, scan_id=first.get('scan_id'), max_files=2)
        self.assertEqual(second['conflicts'][0]['winner_evidence'], 'unknown')
        self.assertEqual(infos.call_count, 2)

    def test_archive_budget_refuses_partial_index_and_does_not_repeat_walk(self):
        path = self.competing()
        self.file('textures/z.dds')
        seen = []

        def query(folder, accept):
            accept(SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='a.bsa'))
            for i in range(5000):
                seen.append(i)
                accept(SimpleNamespace(filePath=str(path.with_name(f'{i}.dds')), archive=''))

        self.organizer.findFileInfos = Mock(side_effect=query)
        rows = self.scan()['conflicts']
        self.assertEqual([r['winner_evidence'] for r in rows], ['unknown', 'unknown'])
        self.assertGreater(len(seen), 0)
        self.assertLessEqual(len(seen), 1024)
        self.assertEqual(self.organizer.findFileInfos.call_count, 1)

    def test_archive_directory_budget_bounds_widely_scattered_missing_files(self):
        self.index(['A', 'B'], self.root / 'mods/A')
        for i in range(20):
            self.file(f'{i}/missing.dds')
        infos = self.file_infos([])
        rows = self.scan()['conflicts']
        self.assertEqual(len(rows), 20)
        self.assertTrue(all(r['winner_evidence'] == 'unknown' for r in rows))
        self.assertLessEqual(infos.call_count, 8)

    def test_guard_or_busy_disk_prevents_directory_work_during_exact_check(self):
        path = self.competing()
        infos = self.file_infos([SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='a.bsa')])
        self.ops.running.add('fixture.exe')
        try:
            self.assertEqual(self.direct()['winner_evidence'], 'unknown')
        finally:
            self.ops.running.clear()
        with patch.object(self.ops.disk_work, 'read_available', return_value=False):
            self.assertIsNone(self.direct()['current_winner'])
        infos.assert_not_called()
        self.assertEqual(self.direct()['archive'], 'a.bsa')

    def test_busy_or_changed_index_cannot_confirm_exact_winner(self):
        path = self.competing()
        infos = self.file_infos([SimpleNamespace(filePath=str(path), origins=['A', 'B'], archive='a.bsa')])
        self.ops.wait_for_native_idle = Mock(side_effect=RuntimeError('busy'))
        self.assertIsNone(self.direct()['current_winner'])
        self.ops.wait_for_native_idle.assert_called_once_with(wait=False)
        self.ops.wait_for_native_idle = Mock(side_effect=[None, RuntimeError('busy')])
        self.assertIsNone(self.direct()['current_winner'])
        infos.assert_not_called()
        self.ops.wait_for_native_idle = None
        path.parent.mkdir()
        path.touch()

        def refreshing(relative):
            self.ops.conflict_scans.invalidate()
            return str(path)
        self.organizer.resolvePath = refreshing
        result = self.direct()
        self.assertEqual(result['winner_evidence'], 'unknown')
        self.assertIsNone(result['winning_physical_path'])
        self.assertIsNone(result['current_winner'])
        self.assertIn('refresh', result['reason'])

    def test_active_file_absent_from_index_is_not_a_clean_result(self):
        self.file(self.relative)
        self.index([])
        self.assertIn('reason', self.pair('not_indexed'))
        self.index([], self.mod_folder)
        self.pair('unknown')

    def test_legacy_origins_retain_unranked_alternatives_and_internal_identity(self):
        path = self.competing()
        path.parent.mkdir()
        path.touch()
        self.organizer.ml.displayName = lambda name: 'Localized display' if name == 'A' else name
        self.index(['A', 'Data', 'B'], path.parent.parent)
        test_conflict_reporting.confirm_loose(self.organizer, path.parent.parent, [self.relative], ['A', 'Data', 'B'])
        row = self.pair('loose', 'A')
        self.assertEqual(row['origins_in_priority_order'], ['A', 'Data', 'B'])
        self.index(['Localized display', 'B'], path.parent.parent)
        self.assertEqual(self.pair('unknown')['origins_in_priority_order'], ['Localized display', 'B'])

    def test_one_to_one_windows_identity_preserves_distinct_origins(self):
        self.file(self.relative)
        # Unicode lowercasing maps Kelvin sign to k. Windows ordinal upcasing
        # keeps this symbol distinct from the ordinary ASCII letter.
        self.index(['B', 'K', '\u212a'], self.mod_folder)
        test_conflict_reporting.confirm_loose(self.organizer, self.mod_folder, [self.relative], ['B', 'K', '\u212a'])
        row = self.pair('loose', 'B')
        self.assertEqual(row['other_providers'], ['K', '\u212a'])
        self.assertEqual(row['relationship'], 'wins')

    def test_foreign_shared_folder_skips_unrelated_resolution(self):
        self.organizer.ml.getMod('B').isForeign = lambda: True
        self.file(self.relative)
        self.file('textures/unrelated.dds')
        self.organizer.getFileOrigins = lambda name: ['B', 'Data'] if name == self.relative else ['Data']
        self.organizer.resolvePath = Mock(side_effect=lambda name: str(self.mod_folder / name))
        result = self.scan()
        self.assertEqual(result['scanned'], 2)
        self.assertEqual([r['path'] for r in result['conflicts']], [self.relative])
        self.organizer.resolvePath.assert_called_once_with(self.relative)

    def test_ignore_only_root_metadata_and_default_hidden_suffix_case_insensitively(self):
        wanted = {'sub/meta.ini', 'sub/ReadMe.txt', 'sub/fomod/asset.txt', 'sub/visible.mohidden.ini'}
        for name in wanted | {'fOmOd/info.xml', 'ReadMe.TXT', 'MeTa.InI', 'sub/a.dds.MoHidden', 'b.MOHIDDEN'}:
            self.file(name)
        self.index(['B', 'A'], self.mod_folder)
        report = self.scan()
        self.assertEqual({row['path'] for row in report['conflicts']}, wanted)
        self.assertEqual(report['scanned'], len(wanted))

