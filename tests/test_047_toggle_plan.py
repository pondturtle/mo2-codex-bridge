"""Disposable single-mod plans. Simulate MO2 refresh, never start an organizer."""
import json
import os
from unittest.mock import patch

import test_operation_fixes as base
from mo2_codex_bridge import mod_toggle as toggle
from mo2_codex_bridge import plugin_order_locks as locks
from mo2_codex_bridge import prospective_plugins as proof


class TogglePlanTests(base.OperationFixture):
    def setUp(self):
        super().setUp()
        self.ml, self.pl = self.organizer.ml, self.organizer.pl
        self.ml.active.remove('B')
        self.ml.write_files()
        self.organizer.getFileOrigins = self.origins
        self.organizer.resolvePath = lambda name: (
            str(self.provider_path(self.available[name]['origin'], name)) if name in self.available else '')

    def origins(self, name):
        if name == 'Master.esm':
            return ['Data']
        return [mod for mod in reversed(self.ml.order) if mod in self.ml.active
                and name in self.registry.get(mod, {})]

    def add(self, name, mod='B', *, masters=('Master.esm',), master=False, light=False):
        spec = dict(masters=list(masters), master=master, light=light)
        self.registry.setdefault(mod, {})[name] = spec
        path = self.provider_path(mod, name)
        path.write_bytes(base.plugin_bytes(**spec))
        return path

    def plan(self, mod='B', active=True):
        saved = {'loadorder.txt': (self.root / 'profile/loadorder.txt').read_bytes()}
        return toggle.plan_toggle(self.ops, self.ops.snapshot(), mod, active, saved=saved)

    def apply(self, plan):
        self.ml.setActive(plan.summary['mod'], plan.summary['active'])
        self.refresh()
        plan.verify(self.ops, self.ops.snapshot())

    def test_asset_only_no_plugin_disk_or_origin_reads_and_unrelated_breakage(self):
        self.add('Child.esp', 'A', masters=['Already missing.esm'])
        self.refresh()
        with (patch.object(proof, '_stable_read') as opened,
              patch.object(self.organizer, 'getFileOrigins') as origins):
            plan = self.plan()
            self.assertEqual(plan.summary['affected_count'], 0)
            self.apply(plan)
            opened.assert_not_called()
            origins.assert_not_called()

    def test_expose_and_remove_sole_winner_with_deterministic_evidence(self):
        self.add('Added.esp', masters=['Child.esp'])
        with patch.object(self.ml, 'setActive') as setter:
            plan = self.plan()
            self.assertEqual(json.dumps(plan.evidence), json.dumps(self.plan().evidence))
            self.assertEqual(plan.summary['added_plugins'], ['Added.esp'])
            setter.assert_not_called()
        self.apply(plan)
        with self.assertRaisesRegex(ValueError, 'active dependent'):
            self.plan('A', False)
        remove = self.plan('B', False)
        self.assertEqual(remove.removed_keys, {'added.esp'})
        self.assertEqual(remove.summary['removed_plugins'], ['Added.esp'])
        self.apply(remove)

    def test_missing_disabled_and_indirect_missing_master_refuse_without_locks(self):
        self.add('New.esp', masters=['Missing.esm'])
        with self.assertRaisesRegex(ValueError, 'Missing or disabled'):
            self.plan()
        self.add('New.esp', masters=['Child.esp'])
        self.pl.active.remove('Child.esp')
        self.pl.refresh_indexes()
        with self.assertRaisesRegex(ValueError, 'Missing or disabled'):
            self.plan()
        self.pl.active.add('Child.esp')
        self.pl.refresh_indexes()
        self.add('Child.esp', 'A', masters=['Absent.esm'])
        self.refresh()
        with self.assertRaisesRegex(ValueError, 'Absent.esm'):
            self.plan()
        self.add('New.esp')
        self.apply(self.plan())

    def test_new_dependency_cycle_and_over_limit_activation(self):
        self.add('One.esp', masters=['Two.esp'])
        self.add('Two.esp', masters=['One.esp'])
        with self.assertRaisesRegex(ValueError, 'master relationships'):
            self.plan()
        self.add('Two.esp')
        with patch.object(toggle, 'SKYRIM_SE_FULL_PLUGIN_LIMIT', 2):
            with self.assertRaisesRegex(ValueError, 'full plugin limit'):
                self.plan()

    def test_fallback_replaces_provider_and_preserves_surviving_choice(self):
        self.pl.active.remove('Child.esp')
        self.pl.refresh_indexes()
        self.add('Child.esp', light=True)
        plan = self.plan()
        self.assertEqual(plan.summary['changed_providers'], [{'plugin': 'Child.esp', 'from': 'A', 'to': 'B'}])
        self.apply(plan)
        fallback = self.plan('B', False)
        self.assertEqual(fallback.summary['changed_providers'][0]['to'], 'A')
        self.apply(fallback)
        self.assertNotIn('Child.esp', self.pl.active)

    def test_fallback_missing_master_and_full_slot_regression(self):
        self.add('Child.esp', light=True)
        self.apply(self.plan())
        with patch.object(toggle, 'SKYRIM_SE_FULL_PLUGIN_LIMIT', 1):
            with self.assertRaisesRegex(ValueError, 'full plugin limit'):
                self.plan('B', False)
        self.add('Child.esp', 'A', masters=['Unseen.esm'])
        with self.assertRaisesRegex(ValueError, 'Unseen.esm'):
            self.plan('B', False)

    def test_lower_priority_toggle_leaves_winner(self):
        self.add('Child.esp')
        self.ml.order.reverse()
        plan = self.plan()
        self.assertEqual(plan.summary['unchanged_winners'], ['Child.esp'])
        self.apply(plan)
        self.apply(self.plan('B', False))

    def test_refuse_ambiguous_disabled_and_unindexed_providers(self):
        self.add('Child.esp')
        self.apply(self.plan())
        for origins, reason in [(['B', 'A', 'C'], 'Multiple fallback'),
                                (['B', 'Unknown'], 'lower-priority'),
                                (['A'], 'unverified')]:
            with (self.subTest(origins=origins), patch.object(self.organizer, 'getFileOrigins', return_value=origins),
                  self.assertRaisesRegex(ValueError, reason)):
                self.plan('B', False)

    def test_unknown_inventory_or_not_actually_absent(self):
        self.add('Added.esp')
        with (patch.object(self.organizer, 'resolvePath', return_value='unexpected'),
              self.assertRaisesRegex(ValueError, 'absent')):
            self.plan()
        before = self.ops.snapshot()
        before['plugins'][1]['activation_unknown'] = True
        with self.assertRaisesRegex(ValueError, 'unknown'):
            toggle.plan_toggle(self.ops, before, 'B', True)
        with patch.object(self.pl, 'loadOrder', return_value=-1), self.assertRaisesRegex(ValueError, 'index'):
            self.plan()
        with patch.object(self.pl, 'origin', return_value='B'), self.assertRaisesRegex(ValueError, 'inconsistent'):
            self.plan()

    def test_locked_removal_and_shift_refuse_and_new_trailing_plugin_allowed(self):
        with patch.object(locks, 'live_locked_names', return_value=('Child.esp',)):
            with self.assertRaises(ValueError) as error:
                self.plan('A', False)
            self.assertEqual(error.exception.bridge_failure['reason'], 'native_plugin_order_locked')
            self.add('Tail.esp')
            self.assertEqual(self.plan().evidence['locks'], {'child.esp': 1})
            saved = self.root / 'profile/loadorder.txt'
            saved.write_bytes(b'Master.esm\nTail.esp\nChild.esp\n')
            with self.assertRaisesRegex(ValueError, 'reappearing'):
                self.plan()
            self.add('Early.esm', master=True)
            with self.assertRaises(ValueError) as error:
                self.plan()
            self.assertEqual(error.exception.bridge_failure['reason'], 'native_plugin_order_locked')

    def test_same_size_timestamp_header_edit_changes_evidence_on_either_side(self):
        target = self.add('Child.esp')
        self.apply(self.plan())
        for file in (target, self.provider_path('A', 'Child.esp')):
            with self.subTest(path=file):
                plan = self.plan('B', False)
                stat = file.stat()
                data = bytearray(file.read_bytes())
                data[34] ^= 1  # HEDR record count is outside the projected dependency facts.
                file.write_bytes(data)
                os.utime(file, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertNotEqual(plan.evidence, self.plan('B', False).evidence)
        self.ml.setActive('B', False)
        self.refresh()
        with self.assertRaisesRegex(RuntimeError, 'files or provider'):
            plan.verify(self.ops, self.ops.snapshot())

    def test_postconditions_include_all_choices_and_indexes_even_on_asset_only(self):
        plan = self.plan()
        self.apply(plan)
        self.pl.active.remove('Child.esp')
        with self.assertRaisesRegex(ValueError, 'index'):
            plan.verify(self.ops, self.ops.snapshot())
        self.pl.refresh_indexes()
        with self.assertRaisesRegex(RuntimeError, 'activation'):
            plan.verify(self.ops, self.ops.snapshot())

    def test_postconditions_require_forecast_visibility_and_indexed_path(self):
        self.add('New.esp')
        plan = self.plan()
        with self.assertRaisesRegex(RuntimeError, 'inventory'):
            plan.verify(self.ops, self.ops.snapshot())
        self.apply(plan)
        with (patch.object(self.organizer, 'getFileOrigins', return_value=['B', 'A']),
              self.assertRaisesRegex(RuntimeError, 'indexed plugin')):
            plan.verify(self.ops, self.ops.snapshot())
        with (patch.object(self.organizer, 'resolvePath', return_value=str(self.root / 'mods/A/New.esp')),
              self.assertRaisesRegex(ValueError, 'provider')):
            plan.verify(self.ops, self.ops.snapshot())

    def test_order_of_new_names_belongs_to_mo2_but_survivors_and_masters_are_fixed(self):
        self.add('Z.esp')
        self.add('Y.esp', masters=['Z.esp'])
        plan = self.plan()
        self.apply(plan)
        self.pl.order[-2:] = list(reversed(self.pl.order[-2:]))
        self.pl.refresh_indexes()
        with self.assertRaisesRegex(RuntimeError, 'master order'):
            plan.verify(self.ops, self.ops.snapshot())
        self.pl.order.reverse()
        self.pl.refresh_indexes()
        with self.assertRaisesRegex(RuntimeError, 'Existing plugin order'):
            plan.verify(self.ops, self.ops.snapshot())

    def test_many_plugins_have_bounded_output_and_complete_evidence(self):
        for i in range(25):
            self.add(f'Extra{i:02}.esp', light=True)
        plan = self.plan()
        self.assertEqual(len(plan.summary['added_plugins']), 24)
        self.assertEqual(plan.summary['omitted'], 1)
        self.assertEqual(len(plan.evidence['projected_providers']), 25)
        self.apply(plan)

    def test_bounded_scan_does_not_open_headers_before_count_check(self):
        with patch.object(proof, '_preview_entries', return_value=[self.root / 'Temp.esp'] * 257):
            with patch.object(proof, '_stable_read') as opened, self.assertRaisesRegex(ValueError, 'limit'):
                self.plan()
            opened.assert_not_called()

    def test_shared_budget_includes_the_previous_winner(self):
        size = self.add('Child.esp').stat().st_size
        with patch.object(toggle, '_HEADER_BUDGET', 2 * size - 1), self.assertRaisesRegex(ValueError, 'read limit'):
            self.plan()

    def test_missing_locked_provider_evidence_preserves_the_native_lock_reason(self):
        with (patch.object(locks, 'live_locked_names', return_value=('Child.esp',)),
              patch.object(toggle, 'read_headers', return_value={}),
              self.assertRaises(ValueError) as error):
            self.plan('A', False)
        self.assertEqual(error.exception.bridge_failure['reason'], 'native_plugin_order_locked')

    def test_direct_read_of_saved_priority_only_for_new_names_under_lock(self):
        with patch.object(self.ops, '_read_routine_profile_files', wraps=self.ops._read_routine_profile_files) as read:
            with patch.object(locks, 'live_locked_names', return_value=('Child.esp',)):
                toggle.plan_toggle(self.ops, self.ops.snapshot(), 'B', True)
                read.assert_not_called()
                self.add('Late.esp')
                before = self.ops.snapshot()
                toggle.plan_toggle(self.ops, before, 'B', True)
                read.assert_called_once_with(before, ('loadorder.txt',))

    def test_header_identity_must_match_the_visible_winner(self):
        self.add('Child.esp', 'A', light=True)
        with self.assertRaisesRegex(ValueError, 'Current winner'):
            self.plan('A', False)

    def test_drop_of_primary_or_replacement_refused(self):
        self.add('Master.esm', masters=(), master=True)
        with self.assertRaisesRegex(ValueError, 'primary plugin'):
            self.plan()
