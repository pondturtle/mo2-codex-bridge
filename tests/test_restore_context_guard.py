"""Exercise the full restore path with multiple setters and context drift."""
import json
from contextlib import ExitStack
from unittest import mock

from test_operation_fixes import OperationFixture


class RestoreContextGuardTests(OperationFixture):
    def restore_checkpoint(self):
        mods, plugins = self.organizer.ml, self.organizer.pl
        for name in ('C', 'D', 'E'):
            self.organizer.createMod(name)
            mods.setActive(name, True)
        self.registry['A']['Twin.esp'] = dict(self.registry['A']['Child.esp'])
        self.refresh()
        plugins.active.remove('Twin.esp')
        plugins.refresh_indexes()
        plugins.write_files()
        expected = {
            name: (self.root / 'profile' / name).read_bytes()
            for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt')
        }
        backup_id = self.change('set_mod_priority', mod='E', priority=0)['backup_id']
        mods.order[:] = ['E', 'D', 'C', 'B', 'A']
        mods.active.difference_update(('B', 'C'))
        mods.write_files()
        plugins.order[:] = ['Master.esm', 'Twin.esp', 'Child.esp']
        plugins.active = {'Master.esm', 'Twin.esp'}
        plugins.refresh_indexes()
        plugins.write_files()
        return backup_id, expected

    def test_multiple_setters_only_read_full_inventory_at_validation_points(self):
        backup_id, expected = self.restore_checkpoint()
        mods, plugins = self.organizer.ml, self.organizer.pl
        with (mock.patch.object(self.ops, 'snapshot', wraps=self.ops.snapshot) as snapshot,
              mock.patch.object(mods, 'setPriority', wraps=mods.setPriority) as mod_moves,
              mock.patch.object(mods, 'setActive', wraps=mods.setActive) as mod_states,
              mock.patch.object(plugins, 'setState', wraps=plugins.setState) as plugin_states):
            result = self.change('restore_order', backup_id=backup_id)

        self.assertEqual(len(mod_moves.call_args_list), 4)
        self.assertEqual(mod_states.call_args_list, [mock.call('C', True), mock.call('B', True)])
        self.assertEqual(plugin_states.call_args_list,
                         [mock.call('Twin.esp', self.ops.m.PluginState.INACTIVE),
                          mock.call('Child.esp', self.ops.m.PluginState.ACTIVE)])
        self.assertEqual(set(result['verified_files']), set(expected))
        for name, contents in expected.items():
            self.assertEqual((self.root / 'profile' / name).read_bytes(), contents)
        self.assertEqual(snapshot.call_count, 9)  # Saved verification reuses the preflight goal.

    def test_drift_between_mod_setters_blocks_later_setters_and_records_first(self):
        organizer = self.organizer
        ops = self.ops
        changed_path = str(self.root / 'other')
        changed_game = mock.Mock(wraps=organizer.managedGame())
        changed_game.gameShortName.return_value = 'OtherGame'
        context_error = 'Profile or physical context changed'
        cases = [
            (organizer, 'profileName', lambda: 'Other', context_error),
            (organizer, 'profilePath', lambda: changed_path, context_error),
            (organizer, 'modsPath', lambda: changed_path, context_error),
            (organizer, 'downloadsPath', lambda: changed_path, context_error),
            (organizer, 'overwritePath', lambda: changed_path, context_error),
            (organizer, 'managedGame', lambda: changed_game, context_error),
            (ops, 'data', self.root / 'other-data', context_error),
            (ops, 'running', {'FixtureTool.exe'}, 'A game or MO2 tool started'),
            (ops, 'write_policy_guard', mock.Mock(side_effect=RuntimeError('Permission revoked')),
             'Permission revoked'),
        ]
        mods, plugins = organizer.ml, organizer.pl
        backup_id, _ = self.restore_checkpoint()
        original_order = mods.order[:]
        set_priority = mods.setPriority

        for owner, attribute, replacement, message in cases:
            with self.subTest(attribute=attribute), ExitStack() as during_restore:
                mods.order[:] = original_order
                mods.write_files()
                old_modlist = (self.root / 'profile' / 'modlist.txt').read_bytes()

                def set_priority_then_drift(name, priority):
                    result = set_priority(name, priority)
                    during_restore.enter_context(mock.patch.object(owner, attribute, replacement))
                    return result

                with (mock.patch.object(mods, 'setPriority', side_effect=set_priority_then_drift) as move,
                      mock.patch.object(mods, 'setActive', wraps=mods.setActive) as mod_state,
                      mock.patch.object(plugins, 'setLoadOrder', wraps=plugins.setLoadOrder) as order,
                      mock.patch.object(plugins, 'setState', wraps=plugins.setState) as plugin_state,
                      self.assertRaisesRegex(RuntimeError, message) as caught):
                    self.change('restore_order', backup_id=backup_id)

                move.assert_called_once_with('A', 0)
                mod_state.assert_not_called()
                order.assert_not_called()
                plugin_state.assert_not_called()
                self.assertEqual(plugins.commit_calls, [])
                self.assertEqual(mods.order, ['A', 'E', 'D', 'C', 'B'])
                self.assertNotEqual((self.root / 'profile' / 'modlist.txt').read_bytes(), old_modlist)
                failure = caught.exception.bridge_failure
                self.assertIs(failure['changes_may_have_occurred'], True)
                self.assertEqual(failure['recovery_details'], {
                    'stage': 'restore-mod-priority',
                    'changes_may_have_occurred': True,
                    'completed_steps': [{'mod': 'A', 'priority': 0}],
                    'automatic_rollback_attempted': False,
                })
                journal = json.loads((self.root / 'data/backups' / failure['backup_id']
                                      / 'error.json').read_bytes())
                self.assertEqual(journal['recovery_details'], failure['recovery_details'])

            # End the injected drift before using the documented same-priority
            # recovery path. Each subsequent injection starts with a proven index.
            with self.assertRaisesRegex(RuntimeError, 'conflict index is unverified'):
                ops.dispatch('file_conflict', {'path': 'clash.txt'})
            restored = self.change('set_mod_priority', mod='A', priority=0)
            self.assertTrue(restored['priority_index_refreshed'])
            self.assertNotIn('priority_index_unverified', ops.dispatch('status', {}))
