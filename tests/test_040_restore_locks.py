"""A restore must respect native lock evidence before every mutation phase."""
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import test_bridge
from mo2_codex_bridge.common import atomic_write, encode_backup_snapshot, snapshot_for_backup
from mo2_codex_bridge import operations, plugin_order_locks
from mo2_codex_bridge.plugin_order_locks import saved_locked_positions


class RestoreLockTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.2')
        self.pl = self.organizer.pl
        self.ml = self.organizer.ml
        self.profile = self.root / 'profile'
        self.locks = self.profile / 'lockedorder.txt'
        self.live = self.enterContext(patch.object(plugin_order_locks, 'live_locked_names', return_value=()))
        self.live_order = self.enterContext(patch.object(operations, 'live_locks_present', return_value=False))
        self.ordinary_order = ['Master.esm', 'Before.esp', 'Locked.esp', 'After.esp']

    def plugins(self, order=None, *, inactive=()):
        order = self.ordinary_order if order is None else order
        self.pl.order = list(order)
        self.pl.active = set(order) - set(inactive)
        self.pl.refresh_indexes()
        self.pl.write_files()

    def checkpoint(self):
        folder = self.ops.data / 'backups/restore-fixture'
        folder.mkdir(parents=True)
        atomic_write(folder / 'before.json', encode_backup_snapshot(snapshot_for_backup(self.ops.snapshot())))
        return folder.name

    def saved(self):
        return {name: (self.profile / name).read_bytes() for name in
                ('modlist.txt', 'plugins.txt', 'loadorder.txt')}

    def assert_refusal_without_setters(self, checkpoint, reason):
        saved = self.saved()
        with (patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as move,
              patch.object(self.ml, 'setActive', wraps=self.ml.setActive) as toggle,
              patch.object(self.pl, 'setLoadOrder', wraps=self.pl.setLoadOrder) as reorder,
              patch.object(self.pl, 'setState', wraps=self.pl.setState) as state,
              patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as commit,
              self.assertRaises(ValueError) as response):
            self.change('restore_order', backup_id=checkpoint)
        for setter in [move, toggle, reorder, state, commit]:
            setter.assert_not_called()
        failure = response.exception.bridge_failure
        self.assertEqual(failure['reason'], reason)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertEqual(failure['recovery_details']['completed_steps'], [])
        self.assertEqual(self.saved(), saved)

    def test_saved_lock_refuses_both_mod_and_plugin_moves_before_mutation(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp'])
        self.ml.setPriority('B', 0)
        self.locks.write_bytes(b'# MO2\r\nLocked.esp|1\r\n')
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locked')

    def test_unsaved_lock_refuses_plugin_order_change(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp'])
        self.live_order.return_value = True
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locked')

    def test_dependency_valid_order_that_native_refresh_would_change_is_refused(self):
        self.plugins(['Master.esm', 'Before.esp', 'Other.esm', 'Locked.esp'])
        checkpoint = self.checkpoint()
        self.plugins(['Master.esm', 'Other.esm', 'Before.esp', 'Locked.esp'])
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_would_change')

    def test_enabling_plugin_above_saved_lock_refuses_even_unchanged_priority_order(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(inactive=('Before.esp',))
        self.locks.write_bytes(b'# MO2\r\nLOCKED.ESP|1\r\n')
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locked')

    def test_disabling_plugin_above_unsaved_lock_refuses_without_moving_mods(self):
        self.plugins(inactive=('Before.esp',))
        checkpoint = self.checkpoint()
        self.plugins()
        self.ml.setPriority('B', 0)
        self.live.return_value = ('Locked.esp',)
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locked')

    def test_activation_below_lock_persists_without_reordering(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(inactive=('After.esp',))
        self.locks.write_bytes(b'Locked.esp|2\r\n')
        self.live.return_value = ('Locked.esp',)
        with (patch.object(self.pl, 'setLoadOrder', wraps=self.pl.setLoadOrder) as reorder,
              patch.object(self.pl, 'setState', wraps=self.pl.setState) as state):
            result = self.change('restore_order', backup_id=checkpoint)
        reorder.assert_not_called()
        state.assert_called_once_with('After.esp', test_bridge.PluginState.ACTIVE)
        self.assertTrue(result['persisted'])
        self.assertEqual(self.pl.loadOrder('Locked.esp'), 2)
        self.assertEqual(self.locks.read_bytes(), b'Locked.esp|2\r\n')
        self.assertIn(b'*After.esp', self.saved()['plugins.txt'])

    def test_unavailable_live_result_is_a_no_change_refusal(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(inactive=('After.esp',))
        self.live.side_effect = RuntimeError('No verified native source model')
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locks_unverified')

    def test_ambiguous_saved_locks_are_refused(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(inactive=('After.esp',))
        self.locks.write_bytes(b'Locked.esp|2\r\nlocked.esp|2\r\n')
        self.assert_refusal_without_setters(checkpoint, 'native_plugin_order_locks_unverified')

    def test_lock_appearing_during_mod_refresh_stops_before_plugin_changes(self):
        self.plugins()
        checkpoint = self.checkpoint()
        self.plugins(['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp'])
        self.ml.setPriority('B', 0)
        original_plugins = self.saved()['plugins.txt']

        def refreshed():
            self.locks.write_bytes(b'Locked.esp|1\r\n')

        self.ops.refresh = refreshed
        with (patch.object(self.pl, 'setLoadOrder', wraps=self.pl.setLoadOrder) as reorder,
              self.assertRaises(ValueError) as response):
            self.change('restore_order', backup_id=checkpoint)
        reorder.assert_not_called()
        self.assertEqual(self.organizer.ml.order, ['A', 'B'])
        self.assertEqual(self.saved()['plugins.txt'], original_plugins)
        failure = response.exception.bridge_failure
        self.assertEqual(failure['reason'], 'native_plugin_order_locked')
        self.assertIs(failure['changes_may_have_occurred'], True)
        self.assertIn({'mod': 'A', 'priority': 0}, failure['recovery_details']['completed_steps'])

    def test_saved_lock_reader_distinguishes_a_missing_file_and_exact_indexes(self):
        self.assertEqual(saved_locked_positions(self.profile), {})
        self.locks.write_bytes(b'# MO2\r\nLocked.esp|2\r\nAfter.esp|3\r\n')
        self.assertEqual(saved_locked_positions(self.profile), {'locked.esp': 2, 'after.esp': 3})

