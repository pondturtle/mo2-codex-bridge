"""Regression tests for disabling writes while an archive job processes events."""
from unittest import mock

import test_operation_fixes as fixtures
from mo2_codex_bridge import managed_operations as managed


class WriteRevocationTests(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.allow_writes = True
        self.revoked = False
        self.ops.write_policy_guard = self.check_permission

    def check_permission(self):
        if not self.allow_writes:
            raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')

    def revoke(self):
        self.allow_writes = False
        self.revoked = True

    def update(self):
        return self.change('update_archive', mod='B', archive=str(self.archive),
                           name='Replacement', activate_update=True)

    def assert_recovery(self, error, *, stage, may_have_changed):
        failure = error.bridge_failure
        self.assertEqual(failure['changes_may_have_occurred'], may_have_changed)
        recovery = failure['recovery_details']
        self.assertEqual(recovery['stage'], stage)
        self.assertFalse(recovery['automatic_rollback_attempted'])
        self.assertEqual(failure['backup_id'], recovery['backup_id'])
        self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())
        return recovery

    def test_revocation_at_staged_modlist_wait_preserves_original(self):
        def wait(check, _):
            done = check()
            # A Qt event can toggle permission even after the saved predicate succeeds.
            if not self.revoked:
                self.assertTrue(done)
                self.assertTrue(self.ops.is_active('B'))
                self.assertFalse(self.ops.is_active('Replacement'))
                self.revoke()
            return done

        self.ops.wait_until = wait
        original_priority = self.organizer.ml.priority('B')
        with (mock.patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as activate,
              mock.patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.update()
        self.assertTrue(self.revoked)
        activate.assert_not_called()
        move.assert_not_called()
        self.assertEqual(self.organizer.pl.commit_calls, [])
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(self.organizer.ml.priority('B'), original_priority)
        self.assertFalse(self.ops.is_active('Replacement'))
        recovery = self.assert_recovery(caught.exception, stage='verify-mod-save', may_have_changed=True)
        self.assertEqual(recovery['previous_mod'], {'name': 'B', 'was_active': True})
        self.assertEqual(recovery['staged_mod'], {'name': 'Replacement', 'active_when_staged': False})

    def test_revocation_after_replacement_activation_preserves_both_mods(self):
        def wait(check, _):
            done = check()
            if self.ops.is_active('Replacement') and not self.revoked:
                self.assertTrue(done)
                self.assertTrue(self.ops.is_active('B'))
                self.revoke()
            return done

        self.ops.wait_until = wait
        with (mock.patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as activate,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.update()
        self.assertTrue(self.revoked)
        activate.assert_called_once_with('Replacement', True)
        self.assertTrue(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        recovery = self.assert_recovery(caught.exception, stage='verify-plugin-save', may_have_changed=True)
        self.assertIn({'mod': 'Replacement', 'active': True, 'previous_still_active': True},
                      recovery['completed_steps'])

    def test_revocation_immediately_before_native_install_makes_no_mod_changes(self):
        before = self.ops.snapshot()
        verify = managed.verify_archive_identity

        def verify_then_revoke(*args):
            verify(*args)
            self.revoke()

        with (mock.patch.object(managed, 'verify_archive_identity', side_effect=verify_then_revoke),
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.update()
        self.assertTrue(self.revoked)
        self.assertEqual(self.install_calls, [])
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(self.organizer.pl.commit_calls, [])
        self.assert_recovery(caught.exception, stage='native-install', may_have_changed=False)

    def test_revocation_during_native_install_avoids_follow_up_refresh(self):
        self.install_hook = lambda _: self.revoke()
        with (mock.patch.object(self.ops, 'refresh', wraps=self.ops.refresh) as refresh,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.update()
        refresh.assert_not_called()
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        recovery = self.assert_recovery(caught.exception, stage='native-install', may_have_changed=True)
        self.assertIn({'installed': 'Replacement'}, recovery['completed_steps'])
        self.assertEqual(recovery['staged_mod'], {'name': 'Replacement'})

    def test_revocation_during_native_refresh_blocks_follow_up_placement(self):
        refresh = self.ops.refresh

        def revoke_after_refresh():
            refresh()
            self.revoke()

        self.ops.refresh = revoke_after_refresh
        with (mock.patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.install_change(active=False, priority=0)
        self.assertTrue(self.revoked)
        move.assert_not_called()
        self.assertFalse(self.ops.is_active('New version'))
        self.assertEqual(self.organizer.ml.order, ['A', 'B', 'New version'])
        self.assert_recovery(caught.exception, stage='native-install', may_have_changed=True)

    def test_revocation_before_save_signal_blocks_even_an_unchanged_priority(self):
        read_priority = self.organizer.pl.priority
        entering_commit = False
        persist = managed.PluginPersistence.commit

        def tracked_commit(*args, **kwargs):
            nonlocal entering_commit
            entering_commit = True
            return persist(*args, **kwargs)

        def revoke_on_priority(name):
            if entering_commit:
                self.revoke()
            return read_priority(name)

        with (mock.patch.object(managed.PluginPersistence, 'commit', tracked_commit),
              mock.patch.object(self.organizer.pl, 'priority', side_effect=revoke_on_priority),
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as caught):
            self.install_change(active=False)
        self.assertTrue(self.revoked)
        self.assertEqual(self.organizer.pl.commit_calls, [])
        self.assertFalse(self.ops.is_active('New version'))
        self.assert_recovery(caught.exception, stage='verify-plugin-save', may_have_changed=True)
