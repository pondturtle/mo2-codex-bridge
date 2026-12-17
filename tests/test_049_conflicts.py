"""Two independent profile observations, with digests only for continuation."""
import unittest
from unittest.mock import patch

import test_046_continuations as fixture
from mo2_codex_bridge import operations


class ConflictCostTests(unittest.TestCase):
    setUp = fixture.CursorTests.setUp
    first = fixture.CursorTests.first
    call = fixture.CursorTests.call
    stopped = fixture.CursorTests.stopped

    def whole(self):
        return self.ops.dispatch('mod_conflicts', {'mod': 'B', 'max_files': 8})

    def test_completed_page_needs_no_revision_but_observes_every_row_twice(self):
        pl, ml = self.organizer.pl, self.organizer.ml
        with (patch.object(operations, 'snapshot_revision', wraps=operations.snapshot_revision) as digest,
              patch.object(ml, 'state', wraps=ml.state) as mods,
              patch.object(pl, 'masters', wraps=pl.masters) as plugins):
            result = self.whole()
            self.assertEqual(3, result['scanned'])
            self.assertIsNone(result['next_offset'])
            self.assertEqual(2 * len(pl.order), plugins.call_count)
            self.assertGreaterEqual(mods.call_count, 2 * len(ml.order))
            digest.assert_not_called()
        self.assertFalse(self.scans._scans)

    def test_snapshot_reuses_the_model_not_the_state(self):
        ml = self.organizer.ml
        with (patch.object(self.organizer, 'modList', wraps=self.organizer.modList) as model,
              patch.object(ml, 'state', wraps=ml.state) as read):
            first = self.ops.snapshot()
            ml.active.remove('B')
            second = self.ops.snapshot()
            self.assertNotEqual(first['revision'], second['revision'])
            self.assertEqual(2, model.call_count)
            self.assertEqual(len(ml.order) * 2, read.call_count)

    def test_legacy_and_token_pages_keep_independent_scope_verification(self):
        for explicit in (True, False):
            with self.subTest(explicit=explicit):
                self.organizer.pl.active.add('Child.esp')
                args = self.first()
                self.organizer.pl.active.remove('Child.esp')
                if not explicit:
                    args.pop('scan_id')
                self.stopped(self.call(**args))

    def test_plugin_enumeration_is_independent_of_priority_order(self):
        pl = self.organizer.pl
        with patch.object(pl, 'pluginNames', side_effect=[pl.order[:], pl.order[::-1]]):
            self.assertEqual(self.whole()['scanned'], 3)

    def test_final_comparison_rejects_missing_duplicate_or_shifted_plugin(self):
        pl = self.organizer.pl
        for names in (pl.order[:1], pl.order[:1] * 2, pl.order + pl.order[:1]):
            with self.subTest(names=names), patch.object(pl, 'pluginNames', side_effect=[pl.order[:], names]):
                self.stopped(self.whole())
        for positions in ((0, 0), (1, 0), (-1, 1), (0, 2), (False, 1)):
            with self.subTest(positions=positions), patch.object(pl, 'priority', side_effect=[0, 1, *positions]):
                self.stopped(self.whole())

    def test_noncontiguous_baseline_uses_full_stable_comparison(self):
        pl = self.organizer.pl
        with patch.object(pl, 'priority', side_effect=[4, 4, 4, 4]):
            self.assertEqual(3, self.whole()['scanned'])
        with (patch.object(pl, 'priority', return_value=4),
              patch.object(pl, 'pluginNames', side_effect=[pl.order[:], pl.order[::-1]])):
            self.stopped(self.whole())

    def test_same_size_field_drift_cannot_pass_even_on_one_page(self):
        pl = self.organizer.pl
        for field in ('masters', 'origin', 'isMasterFlagged', 'isLightFlagged', 'loadOrder'):
            original = getattr(pl, field)
            values = [original(n) for n in pl.order]
            changed = {'masters': ['Other.esm'], 'origin': 'B', 'loadOrder': 0}.get(field, not values[1])
            with self.subTest(field=field), patch.object(pl, field, side_effect=[*values, values[0], changed]):
                self.stopped(self.whole())
