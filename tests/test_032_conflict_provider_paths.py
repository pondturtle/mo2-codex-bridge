"""Verify the winning VFS provider independently of other roots."""

import stat
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_conflict_reporting


class ConflictProviderPathTests(unittest.TestCase):
    setUp = test_conflict_reporting.ConflictReportingTests.setUp
    tearDown = test_conflict_reporting.ConflictReportingTests.tearDown
    setUp_bridge = test_conflict_reporting.ConflictReportingTests.setUp_bridge
    file = test_conflict_reporting.ConflictReportingTests.file
    index = test_conflict_reporting.ConflictReportingTests.index

    def report(self):
        return self.ops.dispatch('file_conflict', {'path': self.relative})

    def test_unrelated_overwrite_link_does_not_veto_an_indexed_mod_winner(self):
        winner = self.file(self.relative)
        self.index(['B'], self.mod_folder)
        test_conflict_reporting.confirm_loose(self.organizer, self.mod_folder, [self.relative], ['B'])
        unrelated = Path(self.organizer.overwritePath()) / 'textures'
        original = Path.is_junction
        with patch.object(Path, 'is_junction', lambda path: path == unrelated or original(path)):
            try:
                report = self.report()
            except ValueError as error:
                self.fail(f'Unrelated Overwrite path vetoed the mod winner: {error}')
        self.assertEqual(report['current_winner'], 'B')
        self.assertEqual(Path(report['winning_physical_path']), winner)
        self.assertEqual(winner.read_bytes(), b'disposable fixture')

    def test_linked_actual_provider_and_child_are_unverified_without_traversal(self):
        winner = self.file(self.relative)
        self.index(['B'], self.mod_folder)
        lstat = Path.lstat
        for unsafe in (self.mod_folder, winner.parent):
            with self.subTest(path=unsafe.name):
                def reparse(path, *args, **kwargs):
                    if path == unsafe:
                        return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                    if path.is_relative_to(unsafe):
                        self.fail('Provider verification traversed a linked directory')
                    return lstat(path, *args, **kwargs)

                with patch.object(Path, 'lstat', reparse):
                    report = self.report()
                self.assertIsNone(report['current_winner'])
                self.assertIsNone(report['winning_physical_path'])
                self.assertIn('linked', report['reason'])

    def test_actual_overwrite_winner_and_missing_member_without_archive_evidence(self):
        overwrite = Path(self.organizer.overwritePath())
        overwrite.joinpath(self.relative).parent.mkdir()
        overwrite.joinpath(self.relative).write_bytes(b'actual overwrite')
        self.index(['Overwrite'], overwrite)
        test_conflict_reporting.confirm_loose(self.organizer, overwrite, [self.relative], ['Overwrite'])
        overwritten = self.report()
        self.assertEqual(overwritten['current_winner'], 'Overwrite')
        self.assertEqual(Path(overwritten['winning_physical_path']), overwrite / self.relative)

        # A stale origin and a virtual archive member can have the same indexed path.
        self.index(['B'], self.mod_folder)
        self.assertFalse((self.mod_folder / self.relative).exists())
        missing = self.report()
        self.assertIsNone(missing['current_winner'])
        self.assertIsNone(missing['winning_physical_path'])
        self.assertEqual(missing['winner_evidence'], 'unknown')

    def test_unsafe_relative_path_is_refused_before_calling_mo2(self):
        with patch.object(self.organizer, 'getFileOrigins', side_effect=AssertionError('MO2 was queried')):
            for name in ('textures/../outside.dds', '/textures/absolute.dds', 'textures/file.dds:stream'):
                with self.subTest(name=name), self.assertRaises(ValueError):
                    self.ops.dispatch('file_conflict', {'path': name})
