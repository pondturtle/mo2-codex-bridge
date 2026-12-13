"""Changing plugin inventory and activation at native write boundaries."""
import json
import unittest
from unittest.mock import patch

import test_040_restore_locks as fixture
import test_bridge


class PluginTimingTests(unittest.TestCase):
    setUp = fixture.RestoreLockTests.setUp
    tearDown = fixture.RestoreLockTests.tearDown
    plugins = fixture.RestoreLockTests.plugins
    change = fixture.RestoreLockTests.change
    saved = fixture.RestoreLockTests.saved
    checkpoint = fixture.RestoreLockTests.checkpoint

    def assert_stopped(self, failure, before, *, partial):
        info = failure.exception.bridge_failure
        self.assertIs(info['changes_may_have_occurred'], partial)
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.pl.commit_calls, [])
        folder = self.ops.data / 'backups' / info['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        receipt = json.loads((folder / 'error.json').read_bytes())
        self.assertIs(receipt['changes_may_have_occurred'], partial)
        self.assertEqual(receipt.get('recovery_details'), info.get('recovery_details'))
        return receipt.get('recovery_details')

    def arm_toggle(self, edit):
        prepare = self.ops._prepare_routine_plugin_write

        def arm(*args):
            guard = prepare(*args)
            self.ops.write_policy_guard = edit
            return guard

        return patch.object(self.ops, '_prepare_routine_plugin_write', side_effect=arm)

    def test_toggle_refuses_late_membership_and_order_changes_in_both_directions(self):
        target = 'After.esp'
        for enable in (True, False):
            for kind in ('add-known', 'add-unknown', 'remove', 'replace', 'duplicate', 'reorder'):
                self.ops.write_policy_guard = None
                self.plugins(inactive=(target,) if enable else ())
                before = self.saved()
                state = self.pl.state

                def edit():
                    self.ops.write_policy_guard = None
                    if kind.startswith('add'):
                        self.pl.order.append('New.esp')
                    elif kind == 'remove':
                        self.pl.order.remove('Locked.esp')
                    elif kind == 'replace':
                        self.pl.order[2] = 'New.esp'
                    elif kind == 'duplicate':
                        self.pl.order.append('Locked.esp')
                    else:
                        self.pl.order[1:3] = reversed(self.pl.order[1:3])

                def activation(name):
                    return None if kind == 'add-unknown' and name == 'New.esp' else state(name)

                with (self.subTest(enable=enable, kind=kind), self.arm_toggle(edit),
                      patch.object(self.pl, 'state', side_effect=activation),
                      patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
                      self.assertRaises(RuntimeError) as failure):
                    self.change('set_plugin_active', plugin=target, active=enable)
                setter.assert_not_called()
                self.assertEqual(target in self.pl.active, not enable)
                details = self.assert_stopped(failure, before, partial=False)
                self.assertEqual(details['stage'], 'plugin-preflight')

    def test_toggle_refuses_a_plugin_added_while_sampling_the_old_rows(self):
        state = self.pl.state
        before = self.saved()
        armed = False

        def arm():
            nonlocal armed
            armed = True

        def activation(name):
            if armed and name == 'Master.esm' and 'Added.esp' not in self.pl.order:
                self.pl.order.append('Added.esp')
            return state(name)

        with (self.arm_toggle(arm), patch.object(self.pl, 'state', side_effect=activation),
              patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
              self.assertRaises(RuntimeError) as failure):
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        setter.assert_not_called()
        self.assert_stopped(failure, before, partial=False)

    def test_new_plugin_in_last_save_guard_stops_before_save_signal(self):
        before = self.saved()

        def edit(*args):
            if setter.called:
                self.pl.order.append('New.esp')
            return ()

        self.live.side_effect = edit
        with (patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
              self.assertRaises(RuntimeError) as failure):
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        setter.assert_called_once()
        self.assertNotIn('Child.esp', self.pl.active)
        self.assert_stopped(failure, before, partial=True)

    def test_restore_refuses_unavailable_or_changed_target_after_reorder(self):
        self.plugins(inactive=('Before.esp',))
        checkpoint = self.checkpoint()
        for target in ('Before.esp', 'After.esp'):
            enable = target == 'After.esp'
            for kind in ('unknown', 'changed', 'sibling', 'added', 'wrong-order', 'policy'):
                self.ops.write_policy_guard = None
                self.plugins(['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp'],
                             inactive=('Before.esp', 'After.esp') if enable else ())
                before = self.saved()
                reorder = self.pl.setLoadOrder
                state = self.pl.state

                def apply_order(order):
                    if kind != 'wrong-order':
                        reorder(order)
                    if kind == 'changed':
                        self.pl.active.symmetric_difference_update([target])
                    elif kind == 'sibling':
                        self.pl.active.discard('Locked.esp')
                    elif kind == 'added':
                        self.pl.order.append('New.esp')
                    elif kind == 'policy':
                        self.ops.write_policy_guard = lambda: self.pl.active.symmetric_difference_update([target])

                def activation(name):
                    return None if kind == 'unknown' and name == target and move.called else state(name)

                with (self.subTest(target=target, kind=kind),
                      patch.object(self.pl, 'setLoadOrder', side_effect=apply_order) as move,
                      patch.object(self.pl, 'state', side_effect=activation),
                      patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
                      self.assertRaises((ValueError, RuntimeError)) as failure):
                    self.change('restore_order', backup_id=checkpoint)
                move.assert_called_once()
                setter.assert_not_called()
                self.assertEqual(target in self.pl.active, enable if kind in ('changed', 'policy') else not enable)
                details = self.assert_stopped(failure, before, partial=True)
                self.assertEqual(details['completed_steps'], [{'plugin_order_setter_returned': True}])

    def test_restore_rechecks_later_targets_within_each_pass(self):
        order = [*self.ordinary_order, 'Other.esp']
        self.plugins(order, inactive=('Before.esp', 'Locked.esp'))
        checkpoint = self.checkpoint()
        for enable, first, second in ((False, 'Locked.esp', 'Before.esp'), (True, 'After.esp', 'Other.esp')):
            self.plugins(order, inactive=order[1:] if enable else ())
            before = self.saved()
            state = self.pl.state

            def activation(name):
                return None if name == second and setter.called else state(name)

            with (self.subTest(enable=enable),
                  patch.object(self.pl, 'state', side_effect=activation),
                  patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
                  self.assertRaises((ValueError, RuntimeError)) as failure):
                self.change('restore_order', backup_id=checkpoint)
            setter.assert_called_once_with(first, test_bridge.PluginState.ACTIVE if enable
                                           else test_bridge.PluginState.INACTIVE)
            self.assertEqual(second in self.pl.active, not enable)
            details = self.assert_stopped(failure, before, partial=True)
            self.assertEqual(details['completed_steps'], [{'plugin': first, 'requested_active': enable}])

    def test_restore_refuses_later_target_that_moved_despite_a_known_state(self):
        self.plugins(inactive=('Before.esp', 'Locked.esp'))
        checkpoint = self.checkpoint()
        self.plugins()
        set_state = self.pl.setState

        def move_target(name, state):
            set_state(name, state)
            self.pl.order[1:3] = reversed(self.pl.order[1:3])

        before = self.saved()
        with (patch.object(self.pl, 'setState', side_effect=move_target) as setter,
              self.assertRaisesRegex(RuntimeError, 'priority changed') as failure):
            self.change('restore_order', backup_id=checkpoint)
        setter.assert_called_once_with('Locked.esp', test_bridge.PluginState.INACTIVE)
        self.assertIn('Before.esp', self.pl.active)
        self.assert_stopped(failure, before, partial=True)

    def test_restore_reorders_then_disables_and_enables_in_planned_order(self):
        self.plugins(inactive=('Before.esp', 'Locked.esp'))
        checkpoint = self.checkpoint()
        self.plugins(['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp'], inactive=('After.esp',))
        with patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter:
            result = self.change('restore_order', backup_id=checkpoint)
        self.assertTrue(result['persisted'])
        self.assertEqual([call.args for call in setter.call_args_list],
                         [('Locked.esp', test_bridge.PluginState.INACTIVE),
                          ('Before.esp', test_bridge.PluginState.INACTIVE),
                          ('After.esp', test_bridge.PluginState.ACTIVE)])
        self.assertEqual(len(self.pl.commit_calls), 1)
        self.assertEqual(self.pl.order, self.ordinary_order)
        self.assertEqual(self.pl.active, {'Master.esm', 'After.esp'})
        self.assertEqual(self.saved()['plugins.txt'].splitlines()[1:],
                         [b'Before.esp', b'Locked.esp', b'*After.esp'])
