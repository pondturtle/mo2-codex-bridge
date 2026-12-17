"""Strict native priority proof and retained lock read budgets."""
import unittest
from unittest.mock import patch

import test_040_restore_locks as fixture
from mo2_codex_bridge.persistence import PluginPersistence
from mo2_codex_bridge.plugin_order_locks import verified_locks, verify_retained_locks


class NativePriorityTests(unittest.TestCase):
    setUp = fixture.RestoreLockTests.setUp
    tearDown = fixture.RestoreLockTests.tearDown
    plugins = fixture.RestoreLockTests.plugins
    saved = fixture.RestoreLockTests.saved

    def commit(self):
        return PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until)

    def test_equal_sorted_order_cannot_hide_invalid_native_priorities(self):
        self.plugins()
        commit = self.commit()
        order = self.pl.order.copy()
        expected = dict.fromkeys(order, True)
        before = self.saved()
        for positions in ((0, 0, 2, 3), (-1, 1, 2, 3), (0, 1, 2, 4), (0, True, 2, 3)):
            self.plugins()
            self.pl.commit_calls.clear()
            with self.subTest(positions=positions):
                with (patch.object(self.pl, 'priority', new=dict(zip(order, positions)).__getitem__),
                      self.assertRaisesRegex(RuntimeError, 'inventory or order')):
                    commit.commit(order, expected)
                self.assertEqual(self.pl.commit_calls, [])
                self.assertEqual(self.saved(), before)

    def test_stale_save_anchor_never_becomes_a_move(self):
        self.plugins()
        commit = self.commit()
        native = self.pl.priority
        first = True
        armed = False
        check = commit.check_live

        def arm(*args, **kwargs):
            nonlocal armed
            check(*args, **kwargs)
            armed = True

        def priority(name):
            nonlocal first
            if armed and first and name == commit.anchor:
                first = False
                return native(name) + 1
            return native(name)

        before = self.saved()
        with (patch.object(commit, 'check_live', side_effect=arm),
              patch.object(self.pl, 'priority', new=priority),
              self.assertRaisesRegex(RuntimeError, 'anchor')):
            commit.commit(self.pl.order, dict.fromkeys(self.pl.order, True), before_write=lambda: None)
        self.assertFalse(first)
        self.assertEqual(self.pl.commit_calls, [])
        self.assertEqual(self.saved(), before)

    def test_native_source_order_can_differ_from_priority(self):
        self.plugins()
        commit = self.commit()
        native = list(reversed(self.pl.order))
        with patch.object(self.pl, 'pluginNames', return_value=native):
            commit.check_live(self.pl.order, dict.fromkeys(self.pl.order, True))
            native[0] = native[1]
            with self.assertRaisesRegex(RuntimeError, 'inventory or order'):
                commit.check_live(self.pl.order, dict.fromkeys(self.pl.order, True))

    def test_retained_proof_reads_only_locked_indices_and_rejects_late_locks(self):
        self.plugins()
        self.live.return_value = ('Locked.esp',)
        self.locks.write_bytes(b'LOCKED.ESP|2\r\n')
        proof = verified_locks(self.ops, self.ops.snapshot())
        transition = self.pl.order, dict.fromkeys(self.pl.order, True)
        with (patch.object(self.pl, 'loadOrder', wraps=self.pl.loadOrder) as index,
              patch.object(self.pl, 'state', wraps=self.pl.state) as state,
              patch.object(self.pl, 'priority', wraps=self.pl.priority) as priority):
            verify_retained_locks(self.ops, proof, transition=transition)
            index.assert_called_once_with('Locked.esp')
            self.assertEqual(state.call_count, len(self.pl.order))
            self.assertEqual(priority.call_count, len(self.pl.order))
        for mode in ('additional_live', 'replacement', 'additional_saved', 'lost_index', 'lost_saved'):
            self.live.return_value = ('Locked.esp',)
            self.locks.write_bytes(b'LOCKED.ESP|2\r\n')
            self.pl.refresh_indexes()
            if mode == 'additional_live':
                self.live.return_value += ('After.esp',)
            elif mode == 'replacement':
                self.live.return_value = ('After.esp',)
            elif mode == 'additional_saved':
                self.locks.write_bytes(b'Locked.esp|2\r\nAfter.esp|3\r\n')
            elif mode == 'lost_saved':
                self.locks.write_bytes(b'')
            else:
                self.pl.derived['Locked.esp'] = -1
            with self.subTest(mode=mode), self.assertRaises(ValueError) as caught:
                verify_retained_locks(self.ops, proof, transition=transition)
            self.assertEqual(caught.exception.bridge_failure['reason'], 'native_plugin_order_locks_unverified')

    def test_retained_rows_include_every_locked_index_and_reject_non_integer_priority(self):
        self.plugins()
        transition = self.pl.order, dict.fromkeys(self.pl.order, True)
        for held in ((), ('Master.esm', 'After.esp')):
            with self.subTest(held=held):
                self.live.return_value = held
                proof = verified_locks(self.ops, self.ops.snapshot())
                with patch.object(self.pl, 'loadOrder', wraps=self.pl.loadOrder) as index:
                    verify_retained_locks(self.ops, proof, transition=transition)
                    self.assertEqual(tuple(c.args[0] for c in index.call_args_list), held)
                positions = dict(zip(self.pl.order, (0, True, 2, 3)))
                with (patch.object(self.pl, 'priority', new=positions.__getitem__),
                      self.assertRaisesRegex(RuntimeError, 'priority changed')):
                    verify_retained_locks(self.ops, proof, transition=transition)
