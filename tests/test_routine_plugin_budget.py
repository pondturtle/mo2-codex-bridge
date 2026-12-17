"""Slot-budget regressions for plugin toggles and native order restores."""
from contextlib import ExitStack
import unittest
from unittest.mock import patch

import test_bridge


class RoutinePluginBudgetTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def populate(self, full_count, *, child_active=False):
        pl = self.organizer.pl
        fillers = [f'Full{n:03}.esp' for n in range(full_count - 1 - int(child_active))]
        pl.order = ['Master.esm', 'ByExtension.ESL', 'Child.esp', *fillers, 'Reserve.esp', 'Flagged.esp']
        pl.active = {'Master.esm', *fillers}
        if child_active:
            pl.active.add('Child.esp')
        pl.isLightFlagged = lambda name: name == 'Flagged.esp'
        pl.hasLightExtension = lambda name: name.lower().endswith('.esl')
        self.save_fixture_plugins()
        self.assertEqual(full_count, self.active_full_count())
        return fillers[-1]

    def save_fixture_plugins(self):
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()

    def active_full_count(self):
        pl = self.organizer.pl
        return sum(not (pl.isLightFlagged(name) or pl.hasLightExtension(name)) for name in pl.active)

    def checkpoint(self):
        return self.change('set_mod_priority', mod='A', priority=1)['backup_id']

    def profile_files(self):
        return {file.name: file.read_bytes() for file in (self.root / 'profile').iterdir()}

    def assert_slot_refusal(self, action, count, **params):
        before = self.profile_files()
        original = self.ops.snapshot()
        pl, ml = self.organizer.pl, self.organizer.ml
        with ExitStack() as stack:
            setters = [stack.enter_context(patch.object(owner, method, wraps=getattr(owner, method)))
                       for owner, method in ((pl, 'setState'), (pl, 'setPriority'), (pl, 'setLoadOrder'),
                                             (ml, 'setActive'), (ml, 'setPriority'))]
            with self.assertRaisesRegex(ValueError, f'{count} full plugins') as caught:
                self.change(action, **params)
            for setter in setters:
                setter.assert_not_called()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.ops.snapshot(), original)
        self.assertEqual(self.profile_files(), before)

    def test_direct_enable_refuses_255th_full_plugin_before_setters(self):
        self.populate(254)
        self.assert_slot_refusal('set_plugin_active', 255, plugin='Child.esp', active=True)

    def test_direct_enable_accepts_254th_with_light_plugins_already_active(self):
        self.populate(253)
        self.organizer.pl.active.update(('Flagged.esp', 'ByExtension.ESL'))
        self.save_fixture_plugins()
        result = self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assertTrue(result['persisted'])
        self.assertEqual(self.active_full_count(), 254)
        self.assertIn('*Child.esp', (self.root / 'profile/plugins.txt').read_text())

    def test_direct_light_flag_and_extension_can_activate_at_full_limit(self):
        self.populate(254)
        for name in ('Flagged.esp', 'ByExtension.ESL'):
            with self.subTest(name=name):
                result = self.change('set_plugin_active', plugin=name, active=True)
                self.assertTrue(result['persisted'])
                self.assertIn(name, self.organizer.pl.active)
                self.assertEqual(self.active_full_count(), 254)

    def test_direct_existing_over_limit_allows_noop_and_deactivation(self):
        self.populate(256, child_active=True)
        self.assertTrue(self.change('set_plugin_active', plugin='Child.esp', active=True)['persisted'])
        self.assertEqual(self.active_full_count(), 256)
        self.assertTrue(self.change('set_plugin_active', plugin='Child.esp', active=False)['persisted'])
        self.assertEqual(self.active_full_count(), 255)
        self.assert_slot_refusal('set_plugin_active', 256, plugin='Child.esp', active=True)

    def test_restore_refuses_archive_flags_outdated_in_backup_before_mod_move(self):
        self.populate(254)
        pl = self.organizer.pl
        pl.isLightFlagged = lambda name: name in {'Child.esp', 'Flagged.esp'}
        pl.active.add('Child.esp')
        self.save_fixture_plugins()
        backup = self.checkpoint()
        pl.isLightFlagged = lambda name: name == 'Flagged.esp'
        pl.active.remove('Child.esp')
        self.save_fixture_plugins()
        self.assert_slot_refusal('restore_order', 255, backup_id=backup)

    def prepare_swap(self, count):
        displaced = self.populate(count, child_active=True)
        backup = self.checkpoint()
        self.organizer.pl.active.remove('Child.esp')
        self.organizer.pl.active.add('Reserve.esp')
        self.save_fixture_plugins()
        self.assertEqual(self.active_full_count(), count)
        self.assertIn(displaced, self.organizer.pl.active)
        return backup

    def test_restore_slot_swap_disables_before_enabling(self):
        backup = self.prepare_swap(254)
        pl = self.organizer.pl
        set_state = pl.setState
        steps = []

        def watch_state(name, state):
            set_state(name, state)
            steps.append((name, state, self.active_full_count()))

        with patch.object(pl, 'setState', side_effect=watch_state):
            result = self.change('restore_order', backup_id=backup)
        self.assertEqual(steps, [('Reserve.esp', test_bridge.PluginState.INACTIVE, 253),
                                 ('Child.esp', test_bridge.PluginState.ACTIVE, 254)])
        self.assertEqual(set(result['verified_files']), {'loadorder.txt', 'plugins.txt', 'modlist.txt'})
        self.assertEqual(self.organizer.ml.order, ['A', 'B'])

    def test_restore_refuses_enable_when_native_disable_did_not_apply(self):
        backup = self.prepare_swap(254)
        pl = self.organizer.pl
        with patch.object(pl, 'setState') as setter:
            with self.assertRaisesRegex(RuntimeError, 'planned disabled plugins') as caught:
                self.change('restore_order', backup_id=backup)
        setter.assert_called_once_with('Reserve.esp', test_bridge.PluginState.INACTIVE)
        self.assertNotIn('Child.esp', pl.active)
        self.assertEqual(self.active_full_count(), 254)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])

    def test_restore_refuses_target_that_loses_light_flag_during_load_order_change(self):
        self.populate(254)
        pl = self.organizer.pl
        pl.active.add('Flagged.esp')
        self.save_fixture_plugins()
        backup = self.checkpoint()
        pl.active.remove('Flagged.esp')
        # Force a real reordering before the simulated header change.
        pl.order[2], pl.order[3] = pl.order[3], pl.order[2]
        self.save_fixture_plugins()
        set_order = pl.setLoadOrder

        def update_order(order):
            set_order(order)
            pl.isLightFlagged = lambda name: False

        with patch.object(pl, 'setLoadOrder', side_effect=update_order), \
                patch.object(pl, 'setState', wraps=pl.setState) as setter:
            with self.assertRaisesRegex(ValueError, 'headers or provider changed before restore activation') as caught:
                self.change('restore_order', backup_id=backup)
        setter.assert_not_called()
        self.assertNotIn('Flagged.esp', pl.active)
        self.assertEqual(self.active_full_count(), 254)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(failure['recovery_details']['stage'], 'restore-pre-enable')
        receipt = self.root / 'data/backups' / failure['backup_id']
        self.assertTrue((receipt / 'before.json').is_file())
        self.assertTrue((receipt / 'error.json').is_file())

    def test_restore_refuses_enable_after_disable_exposes_another_provider(self):
        backup = self.prepare_swap(254)
        pl = self.organizer.pl
        file_origins = self.organizer.getFileOrigins

        def current_origins(name):
            if name == 'Child.esp' and 'Reserve.esp' not in pl.active:
                return ['A', 'B']
            return file_origins(name)

        with patch.object(self.organizer, 'getFileOrigins', side_effect=current_origins), \
                patch.object(pl, 'setState', wraps=pl.setState) as setter:
            with self.assertRaisesRegex(ValueError, 'Ambiguous plugin providers') as caught:
                self.change('restore_order', backup_id=backup)
        setter.assert_called_once_with('Reserve.esp', test_bridge.PluginState.INACTIVE)
        self.assertEqual(self.active_full_count(), 253)
        self.assertNotIn('Child.esp', pl.active)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['error_recorded'])
        self.assertEqual(failure['recovery_details']['stage'], 'restore-pre-enable')

    def test_restore_refuses_new_full_even_if_already_above_limit(self):
        backup = self.prepare_swap(255)
        self.assert_slot_refusal('restore_order', 255, backup_id=backup)

    def test_restore_can_reduce_existing_full_overflow(self):
        self.populate(255)
        backup = self.checkpoint()
        self.organizer.pl.active.add('Child.esp')
        self.save_fixture_plugins()
        self.assertEqual(self.active_full_count(), 256)
        result = self.change('restore_order', backup_id=backup)
        self.assertTrue(result['persisted'])
        self.assertEqual(self.active_full_count(), 255)
        self.assertNotIn('Child.esp', self.organizer.pl.active)
