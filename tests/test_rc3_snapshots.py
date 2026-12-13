"""Archive guard cost and drift tests with only disposable native doubles."""
from unittest.mock import patch

import test_operation_fixes as fixtures


class ArchiveGuardTests(fixtures.OperationFixture):
    def update(self):
        return self.change('update_archive', archive=str(self.archive),
                           mod='B', name='Replacement', activate_update=True)

    def test_refreshes_skip_unusable_models_and_read_fresh_ones(self):
        # Both install and activation refreshes must reach the rebuilt model.
        ml = self.organizer.ml
        activate, snapshot, refresh = ml.setActive, self.ops.snapshot, self.ops.refresh
        observations = []
        stale = False

        def changed(*args):
            nonlocal stale
            stale = True

        def setter(*args):
            result = activate(*args)
            changed()
            return result

        def rebuilt():
            nonlocal stale
            self.assertTrue(stale)
            refresh()
            stale = False
            observations.append('refresh')

        def observe(**kwargs):
            self.assertFalse(stale, 'A discarded snapshot enumerated the stale model')
            result = snapshot(**kwargs)
            if observations and observations[-1] == 'refresh':
                observations.append(tuple(row['name'] for row in result['mods'] if row['active']))
            return result

        self.install_hook = changed
        self.ops.refresh = rebuilt
        self.ops.snapshot = observe
        with patch.object(ml, 'setActive', side_effect=setter):
            result = self.update()
        self.assertTrue(result['active'])
        self.assertFalse(result['previous_mod_active'])
        self.assertEqual(observations, ['refresh', ('A', 'B'), 'refresh',
                                       ('A', 'Replacement', 'B'), 'refresh', ('A', 'Replacement')])

    def test_changed_profile_stops_before_installer_refresh(self):
        self.install_hook = lambda _: setattr(self.organizer, 'profileName', lambda: 'Other')
        with (patch.object(self.ops, 'refresh') as refresh,
              self.assertRaisesRegex(RuntimeError, 'Profile or instance changed') as caught):
            self.install_change(active=True)
        refresh.assert_not_called()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('New version', self.organizer.ml.active)
        self.assertEqual(self.organizer.pl.commit_calls, [])

    def test_launch_after_activation_stops_before_second_refresh(self):
        activate = self.organizer.ml.setActive

        def launch(*args):
            result = activate(*args)
            self.ops.running.add('Fixture tool')
            return result

        with (patch.object(self.organizer.ml, 'setActive', side_effect=launch) as setter,
              patch.object(self.ops, 'refresh', wraps=self.ops.refresh) as refresh,
              self.assertRaisesRegex(RuntimeError, 'tool is running')):
            self.update()
        setter.assert_called_once_with('Replacement', True)
        self.assertEqual(refresh.call_count, 1)
        self.assertTrue({'B', 'Replacement'} <= self.organizer.ml.active)

    def test_activation_drift_during_refresh_preserves_original(self):
        def drift():
            self.refresh()
            self.organizer.ml.active.discard('Replacement')

        self.ops.refresh = drift
        with (patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as setter,
              self.assertRaisesRegex(RuntimeError, 'did not enable the replacement')):
            self.update()
        setter.assert_called_once_with('Replacement', True)
        self.assertEqual(self.organizer.ml.active, {'A', 'B'})

    def test_launch_at_end_of_plugin_save_wait_prevents_success(self):
        def wait(check, timeout):
            result = check()
            if self.organizer.pl.commit_calls:
                self.ops.running.add('Fixture tool')
            return result

        self.ops.wait_until = wait
        with self.assertRaisesRegex(RuntimeError, 'tool is running') as caught:
            self.install_change(active=True)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(failure['recovery_details']['stage'], 'verify-plugin-save')
        self.assertEqual(len(self.organizer.pl.commit_calls), 1)
        self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())
