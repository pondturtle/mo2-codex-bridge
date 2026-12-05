"""Reproduce disagreement between MO2's activation state and file index."""

from unittest import TestCase

import test_conflict_reporting


class ConflictEvidenceTests(TestCase):
    setUp = test_conflict_reporting.ConflictReportingTests.setUp
    tearDown = test_conflict_reporting.ConflictReportingTests.tearDown
    setUp_bridge = test_conflict_reporting.ConflictReportingTests.setUp_bridge
    file = test_conflict_reporting.ConflictReportingTests.file
    index = test_conflict_reporting.ConflictReportingTests.index

    def test_disabled_indexed_winner_is_unknown_from_both_mods(self):
        source_b = self.file(self.relative)
        source_a = self.root / 'mods/A' / self.relative
        source_a.parent.mkdir()
        source_a.write_bytes(b'other fixture bytes')
        self.organizer.ml.setActive('A', False)
        self.index(['A', 'B'], self.root / 'mods/A')
        saved = self.organizer.ml.profile / 'modlist.txt'
        before = self.ops.snapshot(), saved.read_bytes(), source_a.read_bytes(), source_b.read_bytes()

        for name in ('A', 'B'):
            with self.subTest(mod=name):
                result = self.ops.dispatch('mod_conflicts', {'mod': name})
                row, = result['conflicts']
                self.assertEqual(row['relationship'], 'unknown')
                self.assertIsNone(row['current_winner'])
                self.assertEqual(row['origins_in_priority_order'], ['A', 'B'])
                self.assertIn('activation', row['reason'])
        direct = self.ops.dispatch('file_conflict', {'path': self.relative})
        self.assertIsNone(direct.get('current_winner'))
        self.assertIn('activation', direct.get('reason', ''))
        after = self.ops.snapshot(), saved.read_bytes(), source_a.read_bytes(), source_b.read_bytes()
        self.assertEqual(before, after)

    def test_sole_origin_with_different_resolved_path_is_reported(self):
        self.file(self.relative)
        self.index(['B'], self.root / 'mods/A')
        result = self.ops.dispatch('mod_conflicts', {'mod': 'B'})
        self.assertEqual(len(result['conflicts']), 1)
        row, = result['conflicts']
        self.assertEqual(result['scanned'], 1)
        self.assertEqual(row['relationship'], 'unknown')
        self.assertIsNone(row['current_winner'])
        self.assertEqual(row['other_providers'], [])
        self.assertIn('reported path', row['reason'])

        self.index(['B'], self.mod_folder)
        self.assertEqual(self.ops.dispatch('mod_conflicts', {'mod': 'B'})['conflicts'], [])
        direct = self.ops.dispatch('file_conflict', {'path': self.relative})
        self.assertEqual(direct['current_winner'], 'B')
        self.assertNotIn('reason', direct)

    def test_resolved_path_without_indexed_origin_is_reported(self):
        self.file(self.relative)
        self.index([], self.root / 'mods/A')
        result = self.ops.dispatch('mod_conflicts', {'mod': 'B'})
        self.assertEqual(len(result['conflicts']), 1)
        row, = result['conflicts']
        self.assertEqual(row['relationship'], 'unknown')
        self.assertIsNone(row['current_winner'])
        self.assertIn('without an indexed origin', row['reason'])
