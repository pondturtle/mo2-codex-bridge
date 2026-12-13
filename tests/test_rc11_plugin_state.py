"""Unknown plugin activation must survive planning, persistence and diagnostics."""
from enum import Enum
import json
import unittest
from unittest.mock import patch

import test_040_restore_locks as fixture
import test_bridge
from mo2_codex_bridge.persistence import PluginPersistence
from mo2_codex_bridge.planned_profile_state import check_saved_plugins


class Unavailable(Enum):
    MISSING = 99


class PluginStateTests(unittest.TestCase):
    setUp = fixture.RestoreLockTests.setUp
    tearDown = fixture.RestoreLockTests.tearDown
    plugins = fixture.RestoreLockTests.plugins
    change = fixture.RestoreLockTests.change
    saved = fixture.RestoreLockTests.saved
    checkpoint = fixture.RestoreLockTests.checkpoint

    def missing(self, target='Child.esp', when=lambda: True):
        state = self.pl.state
        return patch.object(self.pl, 'state', side_effect=lambda name:
                            Unavailable.MISSING if name == target and when() else state(name))

    def toggle(self, active):
        return self.change('set_plugin_active', plugin='Child.esp', active=active)

    def test_unknown_target_refuses_even_an_apparent_no_op_with_or_without_locks(self):
        for locks in ((), ('Master.esm',)):
            self.live.return_value = locks
            for start in (False, True):
                self.plugins(['Master.esm', 'Child.esp'], inactive=() if start else ('Child.esp',))
                before = self.saved()
                for requested in (False, True):
                    with (self.subTest(locks=locks, start=start, requested=requested), self.missing(),
                          patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
                          self.assertRaisesRegex(ValueError, 'activation is unknown') as refused):
                        self.toggle(requested)
                    self.assertFalse(refused.exception.bridge_failure['changes_may_have_occurred'])
                    self.assertNotIn('backup_id', refused.exception.bridge_failure)
                    setter.assert_not_called()
                    self.assertEqual(self.pl.commit_calls, [])
                    self.assertEqual('Child.esp' in self.pl.active, start)
                    self.assertEqual(self.saved(), before)

    def test_unknown_after_setter_stops_before_save_and_keeps_partial_receipt(self):
        for locks in ((), ('Master.esm',)):
            self.live.return_value = locks
            for requested in (False, True):
                self.plugins(['Master.esm', 'Child.esp'], inactive=('Child.esp',) if requested else ())
                before = self.saved()
                with (self.subTest(locks=locks, requested=requested),
                      patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
                      self.missing(when=lambda: setter.called),
                      self.assertRaisesRegex(RuntimeError, 'unavailable') as partial):
                    self.toggle(requested)
                setter.assert_called_once()
                self.assertEqual(self.pl.commit_calls, [])
                self.assertEqual('Child.esp' in self.pl.active, requested)
                self.assertEqual(self.saved(), before)
                folder = self.ops.data / 'backups' / partial.exception.bridge_failure['backup_id']
                self.assertFalse((folder / 'result.json').exists())
                failure = json.loads((folder / 'error.json').read_bytes())
                self.assertTrue(failure['changes_may_have_occurred'])
                self.assertNotIn('completed_result', failure)
                for name, data in before.items():
                    if name != 'modlist.txt':
                        self.assertEqual((folder / 'saved-profile' / name).read_bytes(), data)

    def test_unknown_after_last_policy_check_blocks_setter(self):
        before = self.saved()
        unavailable = False
        prepare = self.ops._prepare_routine_plugin_write

        def policy():
            nonlocal unavailable
            unavailable = True

        def arm(*args):
            guard = prepare(*args)
            self.ops.write_policy_guard = policy
            return guard

        with (patch.object(self.ops, '_prepare_routine_plugin_write', side_effect=arm),
              self.missing(when=lambda: unavailable),
              patch.object(self.pl, 'setState') as setter,
              self.assertRaisesRegex(RuntimeError, 'before the native setter') as failure):
            self.toggle(False)
        setter.assert_not_called()
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.saved(), before)
        self.assertEqual(self.pl.commit_calls, [])

    def test_unknown_during_last_save_guard_blocks_priority_signal(self):
        before = self.saved()
        unavailable = False

        def policy():
            nonlocal unavailable
            unavailable = setter.called

        self.ops.write_policy_guard = policy
        with (patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
              self.missing(when=lambda: unavailable),
              self.assertRaisesRegex(RuntimeError, 'unavailable') as partial):
            self.toggle(False)
        setter.assert_called_once()
        self.assertTrue(partial.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.pl.commit_calls, [])
        self.assertEqual(self.saved(), before)

    def test_saved_disable_does_not_confirm_unknown_live_state_at_deadline(self):
        finished = False

        def wait(check, timeout):
            nonlocal finished
            self.assertTrue(check())
            finished = True
            return True

        self.ops.wait_until = wait
        with (self.missing(when=lambda: finished), patch.object(self.pl, 'setState', wraps=self.pl.setState) as setter,
              self.assertRaisesRegex(RuntimeError, 'unavailable') as partial):
            self.toggle(False)
        setter.assert_called_once_with('Child.esp', test_bridge.PluginState.INACTIVE)
        self.assertEqual(self.pl.commit_calls, [('Child.esp', 1)])
        self.assertNotIn('Child.esp', self.pl.active)
        self.assertIn(b'Child.esp', self.saved()['plugins.txt'].splitlines())
        self.assertTrue(partial.exception.bridge_failure['changes_may_have_occurred'])

    def test_unknown_inactive_row_cannot_be_reused_as_a_verified_save(self):
        self.plugins(['Master.esm', 'Child.esp'], inactive=('Child.esp',))
        commit = PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until)
        with (self.missing(), self.assertRaisesRegex(RuntimeError, 'unavailable')):
            commit.commit(self.pl.order, {'Master.esm': True, 'Child.esp': False}, reuse_saved=True)
        self.assertEqual(self.pl.commit_calls, [])

    def test_unknown_dependent_or_unrelated_row_blocks_whole_list_writes(self):
        self.plugins(['Master.esm', 'Child.esp', 'Other.esp'], inactive=('Child.esp',))
        before = self.saved()
        with (self.missing(), patch.object(self.pl, 'setState') as setter,
              patch.object(self.pl, 'setLoadOrder') as reorder):
            for plugin in ('Master.esm', 'Other.esp'):
                with self.assertRaisesRegex(ValueError, 'activation is unknown'):
                    self.change('set_plugin_active', plugin=plugin, active=False)
            with self.assertRaisesRegex(ValueError, 'activation is unknown'):
                self.change('set_plugin_order', plugins=list(self.pl.order))
            with self.assertRaisesRegex(ValueError, 'activation is unknown'):
                check_saved_plugins(self.organizer, before, self.ops.snapshot()['plugins'],
                                    allow_inactive_unavailable=True)
        setter.assert_not_called()
        reorder.assert_not_called()
        self.assertEqual(self.saved(), before)

    def test_restore_cannot_turn_a_checkpoint_gap_into_a_disable(self):
        with self.missing():
            checkpoint = self.checkpoint()
        before = self.saved()
        with (patch.object(self.pl, 'setState') as setter, patch.object(self.pl, 'setLoadOrder') as reorder,
              self.assertRaisesRegex(ValueError, 'backup plugin enabled state') as refusal):
            self.change('restore_order', backup_id=checkpoint)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        setter.assert_not_called()
        reorder.assert_not_called()
        self.assertEqual(self.saved(), before)

    def test_unknown_plugin_suppresses_only_activation_comparison(self):
        for inactive in ((), ('Child.esp',)):
            self.plugins(['Master.esm', 'Child.esp'], inactive=inactive)
            self.assertEqual(self.ops.dispatch('profile_state_diff', {})['status'], 'match')
            with self.missing():
                result = self.ops.dispatch('profile_state_diff', {})
            self.assertEqual(result['status'], 'inconclusive')
            self.assertEqual(result['unknown_activation_count'], 1)
            self.assertEqual(result['files']['plugins.txt']['status'], 'inconclusive')
            self.assertNotIn('examples', result['files']['plugins.txt'])
            for name in ('modlist.txt', 'loadorder.txt'):
                self.assertEqual(result['files'][name]['status'], 'match')

    def test_omitted_first_or_last_mod_does_not_become_a_saved_only_difference(self):
        lookup = self.ml.getMod
        for omitted in self.ml.order:
            with (self.subTest(omitted=omitted),
                  patch.object(self.ml, 'getMod', side_effect=lambda n: None if n == omitted else lookup(n))):
                result = self.ops.dispatch('profile_state_diff', {})
            self.assertEqual(result['status'], 'inconclusive')
            self.assertEqual(result['omitted_mod_count'], 1)
            self.assertEqual(result['files']['modlist.txt']['status'], 'inconclusive')
            self.assertNotIn('examples', result['files']['modlist.txt'])
            self.assertEqual(result['files']['plugins.txt']['status'], 'match')

    def test_stale_priority_index_withholds_both_plugin_lists(self):
        self.ops._priority_index_unverified = True
        result = self.ops.dispatch('profile_state_diff', {})
        self.assertTrue(result['priority_index_unverified'])
        self.assertEqual(result['status'], 'inconclusive')
        self.assertEqual(result['files']['modlist.txt']['status'], 'match')
        for name in ('loadorder.txt', 'plugins.txt'):
            self.assertEqual(result['files'][name]['status'], 'inconclusive')
