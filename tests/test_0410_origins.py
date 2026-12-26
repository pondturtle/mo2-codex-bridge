"""Paired physical roots and an independent winner oracle for unmanaged BSA containers."""
from hashlib import sha256
from pathlib import Path
import unittest

import test_conflict_reporting


class DualOrigins(unittest.TestCase):
    # Profile::getActiveMods uses the internal name while MO2's label is localized.
    setUp_bridge = test_conflict_reporting.ConflictReportingTests.setUp_bridge
    tearDown = test_conflict_reporting.ConflictReportingTests.tearDown
    name = 'Unmanaged: TestFixture'
    display = 'Nespravované: TestFixture'
    bsa = 'TestFixture.bsa'

    def setUp(self):
        self.setUp_bridge()
        ml = self.organizer.ml
        data = self.root / 'fixture-game' / 'Data'
        data.mkdir(parents=True)
        self.roots = {self.name: data, 'B': self.root / 'mods/B'}
        self.expected = {}
        for mod, directory in self.roots.items():
            raw = ('fixture:' + mod).encode()
            self.expected[mod] = sha256(raw).digest()
            (directory / self.bsa).write_bytes(raw)
        self.assertNotEqual(*self.expected.values())
        foreign = ml.mods[self.name] = ml.mods.pop('A')
        foreign.name = lambda: self.display
        foreign.isForeign = lambda: True
        foreign.absolutePath = lambda: str(data)
        ml.displayName = lambda n: self.display if n == self.name else n
        ml.order[0] = self.name
        ml.active = set(ml.order)
        ml.write_files()
        self.organizer.pl.origin = lambda n: self.name
        self.organizer.getFileOrigins = lambda path: list(reversed(ml.order)) if path == self.bsa else []
        self.organizer.resolvePath = lambda path: str(self.roots[ml.order[-1]] / path)

    def reports(self):
        dispatch = self.ops.dispatch
        single = dispatch('file_conflict', {'path': self.bsa})
        grouped, = dispatch('file_conflict', {'paths': [self.bsa]})['conflicts']
        page = dispatch('mod_conflicts', {'mod':'B', 'max_files':1})
        self.assertEqual(page['uninspected'], [])
        self.assertIsNone(page['next_offset'])
        row, = page['conflicts']
        return single, grouped, row

    def test_native_keys_and_physical_winners_match_in_both_directions(self):
        for expected, other in [('B', self.name), (self.name, 'B'), ('B', self.name)]:
            if self.organizer.ml.order[-1] != expected:
                self.organizer.ml.setPriority('B', int(expected=='B'))
            test_conflict_reporting.confirm_loose(self.organizer, self.roots[expected], [self.bsa], [expected, other])
            results = self.reports()
            for row in results:
                self.assertEqual(row['origins_in_priority_order'], [expected, other])
                self.assertEqual(row['winner_evidence'], 'loose')
                self.assertEqual(row['current_winner'], expected)
                actual = Path(row['winning_physical_path'])
                self.assertEqual(actual, self.roots[expected]/self.bsa)
                self.assertEqual(sha256(actual.read_bytes()).digest(), self.expected[expected])
            self.assertEqual(results[-1]['relationship'], 'wins' if expected=='B' else 'loses')

    def test_foreign_winner_cannot_be_proved_with_managed_file(self):
        self.organizer.ml.setPriority('B', 0)
        self.organizer.resolvePath = lambda path: str(self.roots['B']/path)
        for row in self.reports():
            self.assertIsNone(row['current_winner'])
            self.assertEqual(row['winner_evidence'], 'unknown')

    def test_unresolved_display_label_never_guessed_from_filename(self):
        self.organizer.ml.setPriority('B', 0)
        self.organizer.getFileOrigins = lambda path: [self.display, 'B']
        for row in self.reports():
            self.assertIsNone(row['current_winner'])
            self.assertEqual(row['winner_evidence'], 'unknown')

    def test_disappearing_foreign_file_does_not_promote_loser(self):
        self.organizer.ml.setPriority('B', 0)
        (self.roots[self.name] / self.bsa).unlink()
        for row in self.reports():
            self.assertIsNone(row['current_winner'])
            self.assertEqual(row['winner_evidence'], 'unknown')
