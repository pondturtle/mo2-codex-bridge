"""Exercise write revocation during organizer calls with disposable MO2 fixtures."""
import json
from unittest import mock

from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.persistence import PluginPersistence
from mo2_codex_bridge.profile_usage import capture_removal_scope
from test_operation_fixes import OperationFixture


class FollowupWritePermissionTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.allow_writes = True
        self.ops.write_policy_guard = self.check_permission

    def check_permission(self):
        if not self.allow_writes:
            raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')

    def revoke(self):
        self.allow_writes = False

    def refresh_then_revoke(self):
        self.refresh()
        self.revoke()

    def restore_checkpoint(self):
        checkpoint = self.change('set_mod_priority', mod='B', priority=0)['backup_id']
        plugins = self.organizer.pl
        plugins.active.remove('Child.esp')
        plugins.refresh_indexes()
        plugins.write_files()
        return checkpoint

    def recover(self, error, *, changed, stage):
        failure = error.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], changed)
        recovery = failure['recovery_details']
        self.assertIs(recovery['changes_may_have_occurred'], changed)
        self.assertEqual(recovery['stage'], stage)
        self.assertFalse(recovery['automatic_rollback_attempted'])
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertTrue((backup / 'before.json').is_file())
        self.assertFalse((backup / 'result.json').exists())
        journal = json.loads((backup / 'error.json').read_bytes())
        self.assertEqual(journal['recovery_details'], recovery)
        return backup, recovery

    def test_restore_revocation_during_refresh_blocks_every_plugin_write(self):
        checkpoint = self.restore_checkpoint()
        self.ops.refresh = self.refresh_then_revoke
        plugins = self.organizer.pl
        plugin_file = self.root / 'profile/plugins.txt'
        saved = plugin_file.read_bytes()
        with (mock.patch.object(plugins, 'setLoadOrder', wraps=plugins.setLoadOrder) as order,
              mock.patch.object(plugins, 'setState', wraps=plugins.setState) as state,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.change('restore_order', backup_id=checkpoint)

        self.assertFalse(self.allow_writes)
        self.assertEqual(self.organizer.ml.order, ['A', 'B'])
        self.assertNotIn('Child.esp', plugins.active)
        self.assertEqual(plugin_file.read_bytes(), saved)
        order.assert_not_called()
        state.assert_not_called()
        self.assertEqual(plugins.commit_calls, [])
        _, recovery = self.recover(caught.exception, changed=True, stage='restore-plugin-state')
        self.assertEqual(recovery['completed_steps'], [{'mod': 'A', 'priority': 0}])

    def test_restore_revocation_during_load_order_write_stops_later_setters(self):
        self.registry['A']['Other.esp'] = dict(self.registry['A']['Child.esp'])
        self.refresh()
        self.organizer.pl.write_files()
        checkpoint = self.restore_checkpoint()
        plugins = self.organizer.pl
        plugins.order[:] = ['Master.esm', 'Other.esp', 'Child.esp']
        plugins.refresh_indexes()
        plugins.write_files()
        set_order = plugins.setLoadOrder

        def set_order_then_revoke(order):
            set_order(order)
            self.revoke()

        with (mock.patch.object(plugins, 'setLoadOrder', side_effect=set_order_then_revoke) as order,
              mock.patch.object(plugins, 'setState', wraps=plugins.setState) as state,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.change('restore_order', backup_id=checkpoint)

        order.assert_called_once()
        state.assert_not_called()
        self.assertNotIn('Child.esp', plugins.active)
        self.assertEqual(plugins.commit_calls, [])
        self.recover(caught.exception, changed=True, stage='restore-plugin-state')

    def test_restore_can_read_back_already_saved_state_after_revocation(self):
        checkpoint = self.restore_checkpoint()
        plugins = self.organizer.pl

        def wait_then_revoke(check, _):
            self.assertTrue(check())
            self.revoke()
            return True

        self.ops.wait_until = wait_then_revoke
        result = self.change('restore_order', backup_id=checkpoint)
        self.assertFalse(self.allow_writes)
        self.assertIn('Child.esp', plugins.active)
        self.assertEqual(plugins.commit_calls, [('Child.esp', 1)])
        self.assertEqual(set(result['verified_files']), {'modlist.txt', 'plugins.txt', 'loadorder.txt'})

    def test_restore_revocation_before_save_signal_preserves_unconfirmed_plugin_state(self):
        checkpoint = self.restore_checkpoint()
        plugins = self.organizer.pl
        saved_path = self.root / 'profile/plugins.txt'
        original_save = saved_path.read_bytes()
        commit = PluginPersistence.commit
        priority = plugins.priority

        def commit_with_revocation(verifier, *args, **kwargs):
            def read_priority_then_revoke(name):
                value = priority(name)
                if name == verifier.anchor:
                    self.revoke()
                return value

            with mock.patch.object(plugins, 'priority', side_effect=read_priority_then_revoke):
                return commit(verifier, *args, **kwargs)

        with (mock.patch.object(PluginPersistence, 'commit', new=commit_with_revocation),
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.change('restore_order', backup_id=checkpoint)

        self.assertIn('Child.esp', plugins.active)
        self.assertEqual(saved_path.read_bytes(), original_save)
        self.assertEqual(plugins.commit_calls, [])
        _, recovery = self.recover(caught.exception, changed=True, stage='verify-plugin-save')
        self.assertIn({'plugin_order_and_states_applied': True}, recovery['completed_steps'])

    def test_removed_mod_preserves_profile_metadata_and_job_when_revoked_before_save(self):
        folder, _ = self.make_disposable()
        expected = (self.root / 'profile' / 'plugins.txt').read_bytes()
        self.ops.refresh = self.refresh_then_revoke
        snapshot = self.ops.snapshot()
        args = {'mod': 'Disposable', 'acknowledge_shared_folder': True,
                'expected_removal_scope': capture_removal_scope(self.ops, 'Disposable')['revision'],
                'expected_profile': snapshot['profile'], 'expected_revision': snapshot['revision']}
        jobs = JobStore(self.ops.data)
        job = {'job_id': 'fixture-removal', 'action': 'remove_mod', 'params': args, 'status': 'running'}
        jobs.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda backup: jobs.link_backup(job, backup)
        with self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught:
            self.ops.dispatch(job['action'], args)

        self.assertFalse(self.allow_writes)
        self.assertFalse(folder.exists())
        self.assertNotIn('Owned.esp', self.organizer.pl.pluginNames())
        self.assertIn(b'Owned.esp', (self.root / 'profile/plugins.txt').read_bytes())
        self.assertEqual(self.organizer.pl.commit_calls, [])
        backup, recovery = self.recover(caught.exception, changed=True, stage='persist-removed-plugin-lists')
        self.assertFalse(recovery['payload_backup_created'])
        self.assertTrue(recovery['restoring_mod_files_requires_user_backup'])
        self.assertIn({'native_remove_returned': True, 'mod': 'Disposable'}, recovery['completed_steps'])
        self.assertEqual((backup / 'saved-profile' / 'plugins.txt').read_bytes(), expected)
        self.assertFalse((backup / 'removed-mod').exists())
        self.assertEqual(json.loads((backup / 'job.json').read_bytes())['job_id'], job['job_id'])

        job.update(status='failed', failure=caught.exception.bridge_failure)
        jobs.complete(job)
        reopened = JobStore(self.ops.data).lookup(job['job_id'], job['action'], args)
        self.assertEqual(reopened['status'], 'failed')
        self.assertEqual(reopened['failure']['backup_id'], backup.name)
        self.assertEqual(reopened['failure']['recovery_details'], recovery)

    def test_separator_revocation_during_refresh_preserves_native_position(self):
        self.ops.refresh = self.refresh_then_revoke
        mods = self.organizer.ml
        with (mock.patch.object(mods, 'setPriority', wraps=mods.setPriority) as move,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.change('create_separator', name='Fixture', priority=0)

        self.assertFalse(self.allow_writes)
        move.assert_not_called()
        self.assertEqual(mods.order, ['A', 'B', 'Fixture_separator'])
        self.assertTrue(mods.getMod('Fixture_separator').isSeparator())
        _, recovery = self.recover(caught.exception, changed=True, stage='set-new-mod-priority')
        self.assertEqual(recovery['completed_steps'], [{'created': 'Fixture_separator'}])

    def test_separator_without_requested_move_can_verify_after_revocation(self):
        self.ops.refresh = self.refresh_then_revoke
        result = self.change('create_separator', name='Fixture')
        self.assertFalse(self.allow_writes)
        self.assertEqual(self.organizer.ml.order, ['A', 'B', 'Fixture_separator'])
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(result['priority'], 2)

    def test_revocation_before_first_native_write_preserves_state(self):
        self.make_disposable()
        checkpoint = self.restore_checkpoint()
        self.revoke()
        before = self.ops.snapshot()
        cases = (
            ('restore_order', {'backup_id': checkpoint}, 'restore-mod-priority'),
            ('remove_mod', {'mod': 'Disposable', 'acknowledge_shared_folder': True}, None),
            ('create_separator', {'name': 'Fixture', 'priority': 0}, 'create-separator'),
        )
        for action, args, stage in cases:
            with self.subTest(action=action):
                with self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught:
                    self.change(action, **args)
                if stage is None:
                    failure = caught.exception.bridge_failure
                    self.assertEqual(failure['phase'], 'preflight')
                    self.assertFalse(failure['changes_may_have_occurred'])
                    self.assertNotIn('backup_id', failure)
                else:
                    _, recovery = self.recover(caught.exception, changed=False, stage=stage)
                    self.assertEqual(recovery['completed_steps'], [])
                self.assertEqual(self.ops.snapshot(), before)
