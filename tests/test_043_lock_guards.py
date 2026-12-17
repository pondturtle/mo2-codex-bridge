"""Guard plugin changes against late native locks and unsupported MO2 versions."""
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_040_restore_locks as fixture


class WriteBoundaries(unittest.TestCase):
    tearDown = fixture.RestoreLockTests.tearDown
    change = fixture.RestoreLockTests.change
    saved = fixture.RestoreLockTests.saved
    checkpoint = fixture.RestoreLockTests.checkpoint
    plugins = fixture.RestoreLockTests.plugins

    def setUp(self):
        fixture.RestoreLockTests.setUp(self)
        self.plugins()
        self.target = ['Master.esm', 'Locked.esp', 'Before.esp', 'After.esp']
        self.original = self.saved()

    def reorder(self):
        return self.change('set_plugin_order', plugins=self.target)

    def toggle(self):
        return self.change('set_plugin_active', plugin='After.esp', active=False)

    def partial(self, method, *, saves=0):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            method()
        failure = caught.exception.bridge_failure
        self.assertIn(failure.get('reason'), ('native_plugin_order_locked', 'native_plugin_order_locks_unverified'))
        self.assertTrue(failure['changes_may_have_occurred'])
        folder = self.ops.data / 'backups' / failure['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        self.assertTrue(json.loads((folder / 'error.json').read_bytes())['changes_may_have_occurred'])
        self.assertEqual(len(self.pl.commit_calls), saves)
        if not saves:
            self.assertEqual(self.saved(), self.original)

    def test_saved_lock_appears_inside_order_setter(self):
        original = self.pl.setLoadOrder

        def add_lock(order):
            original(order)
            self.locks.write_bytes(b'Locked.esp|2\r\n')

        with patch.object(self.pl, 'setLoadOrder', side_effect=add_lock):
            self.partial(self.reorder)
        self.assertEqual(self.pl.order, self.target)
        self.assertEqual(self.locks.read_bytes(), b'Locked.esp|2\r\n')

    def test_unsaved_lock_appears_inside_order_setter(self):
        original = self.pl.setLoadOrder

        def add_lock(order):
            original(order)
            self.live_order.return_value = True
            self.live.return_value = ('Before.esp',)

        with patch.object(self.pl, 'setLoadOrder', side_effect=add_lock):
            self.partial(self.reorder)
        self.assertFalse(self.locks.exists())

    def test_saved_only_lock_cannot_be_overwritten_by_toggle_below_it(self):
        self.locks.write_bytes(b'Locked.esp|2\r\n')
        with patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter, self.assertRaises(ValueError) as caught:
            self.toggle()
        setter.assert_not_called()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.pl.commit_calls, [])
        self.assertEqual(self.locks.read_bytes(), b'Locked.esp|2\r\n')

    def test_live_lock_appears_during_save_signal_from_empty_set(self):
        original = self.pl.setPriority

        def add_lock(*args):
            result = original(*args)
            self.live.return_value = ('Before.esp',)
            return result

        with patch.object(self.pl, 'setPriority', side_effect=add_lock):
            self.partial(self.toggle, saves=1)

    def test_lock_appears_after_last_successful_save_poll(self):
        def wait(predicate, timeout):
            result = predicate()
            self.assertTrue(result)
            self.locks.write_bytes(b'Locked.esp|1\r\n')
            return result

        self.ops.wait_until = wait
        self.partial(self.reorder, saves=1)
        self.assertEqual(self.locks.read_bytes(), b'Locked.esp|1\r\n')

    def test_saved_lock_lost_while_live_icon_retained(self):
        self.live.return_value = ('Locked.esp',)
        self.locks.write_bytes(b'Locked.esp|2\r\n')

        def wait(predicate, timeout):
            result = predicate()
            self.locks.write_bytes(b'# MO2\r\n')
            return result

        self.ops.wait_until = wait
        self.partial(self.toggle, saves=1)

    def test_existing_pending_live_lock_persists_in_saved_file(self):
        self.live.return_value = ('Locked.esp',)

        def wait(predicate, timeout):
            self.locks.write_bytes(b'Locked.esp|2\r\n')
            return predicate()

        self.ops.wait_until = wait
        self.assertTrue(self.toggle()['persisted'])
        self.assertEqual(self.pl.loadOrder('Locked.esp'), 2)
        self.assertEqual(len(self.pl.commit_calls), 1)

    def test_lost_lock_model_during_delay_cannot_confirm(self):
        def wait(predicate, timeout):
            result = predicate()
            self.live.side_effect = RuntimeError('Model unavailable')
            return result

        self.ops.wait_until = wait
        self.partial(self.toggle, saves=1)

    def test_restore_lock_after_order_setter_prevents_next_activation(self):
        self.plugins(self.target, inactive=('After.esp',))
        checkpoint = self.checkpoint()
        self.plugins()
        original = self.pl.setLoadOrder

        def add_lock(order):
            original(order)
            self.locks.write_bytes(b'Locked.esp|2\r\n')

        with patch.object(self.pl, 'setLoadOrder', side_effect=add_lock), patch.object(
                self.pl, 'setState', wraps=self.pl.setState) as setter:
            self.partial(lambda: self.change('restore_order', backup_id=checkpoint))
        setter.assert_not_called()

    def test_restore_lock_between_two_plugin_setters(self):
        self.plugins(inactive=('Before.esp', 'After.esp'))
        checkpoint = self.checkpoint()
        self.plugins()
        original = self.pl.setState

        def add_lock(*args):
            original(*args)
            self.locks.write_bytes(b'Locked.esp|2\r\n')

        with patch.object(self.pl, 'setState', side_effect=add_lock) as setter:
            self.partial(lambda: self.change('restore_order', backup_id=checkpoint))
        self.assertEqual(setter.call_count, 1)
        self.assertIn('Before.esp', self.pl.active)

    def test_unsupported_version_blocks_plugin_writes_but_preserves_inspection(self):
        checkpoint = self.checkpoint()
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.3')
        self.assertEqual(self.ops.dispatch('plugin_order_locks', {})['issues'], ['unsupported_mo2_version'])
        for action in (self.reorder, self.toggle, lambda: self.change('restore_order', backup_id=checkpoint)):
            with self.subTest(action=action.__name__):
                self.plugins()
                with self.assertRaises(ValueError) as caught:
                    action()
                info = caught.exception.bridge_failure
                self.assertFalse(info['changes_may_have_occurred'])
                self.assertNotIn('backup_id', info)
                self.assertIn('unsupported_mo2_version', str(caught.exception))
                self.assertEqual(self.pl.order, self.ordinary_order)
                self.assertEqual(self.saved(), self.original)
                self.assertEqual(self.pl.commit_calls, [])

    def test_supported_version_order_saves_and_rechecks(self):
        self.assertTrue(self.reorder()['persisted'])
        self.assertEqual(self.pl.order, self.target)
        self.assertEqual(len(self.pl.commit_calls), 1)
        self.assertEqual(self.saved()['loadorder.txt'].decode().splitlines()[1:], self.target)
