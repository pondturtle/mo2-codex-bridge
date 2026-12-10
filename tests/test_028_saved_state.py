"""Exercise archive and removal saved-profile protection with a disposable organizer."""

import os
import unittest
from unittest.mock import patch

from mo2_codex_bridge import managed_operations
from mo2_codex_bridge.planned_profile_state import PROFILE_FILES
from mo2_codex_bridge.profile_usage import capture_removal_scope
from test_operation_fixes import OperationFixture


class ManagedSavedStateTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.make_disposable()
        self.removal_scope = capture_removal_scope(self.ops, 'Disposable')['revision']
        self.profile = self.root / 'profile'
        self.backups = self.ops.data / 'backups'

    def read_lists(self, folder=None):
        folder = self.profile if folder is None else folder
        return {name: (folder / name).read_bytes() for name in PROFILE_FILES}

    def edit_saved_choice(self, name):
        path = self.profile / name
        original = path.read_bytes()
        changed = self.disabled_choice(original, name)
        path.write_bytes(changed)
        return changed

    def disabled_choice(self, data, name):
        before, after = (b'+A', b'-A') if name == 'modlist.txt' else (b'*Child.esp', b'Child.esp')
        lines = data.splitlines(keepends=True)
        row, = [line for line in lines if line.rstrip(b'\r\n') == before]
        return data.replace(row, after + row[len(before):], 1)

    def execute(self, action):
        if action == 'install_archive':
            return self.install_change(active=False)
        if action == 'update_archive':
            return self.change(action, mod='B', archive=str(self.archive), name='Updated', activate_update=True)
        return self.change(action, mod='Disposable', acknowledge_shared_folder=True,
                           expected_removal_scope=self.removal_scope)

    def assert_preflight_refusal(self, action, reason):
        with (patch.object(self.organizer.ml, 'removeMod', wraps=self.organizer.ml.removeMod) as remove,
              self.assertRaises(RuntimeError) as caught):
            self.execute(action)
        remove.assert_not_called()
        self.assertEqual(self.install_calls, [])
        self.assertTrue((self.root / 'mods/Disposable').is_dir())
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['phase'], 'preflight')
        self.assertEqual(failure['reason'], reason)
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertEqual(failure['next_read_only_check'], {'action': 'profile_state_diff', 'params': {}})
        return failure

    def test_all_three_operations_preserve_unrelated_saved_mod_and_plugin_choices(self):
        before = self.read_lists()
        for action in ('install_archive', 'update_archive', 'remove_mod'):
            for name in ('modlist.txt', 'plugins.txt'):
                with self.subTest(action=action, file=name):
                    changed = self.edit_saved_choice(name)
                    failure = self.assert_preflight_refusal(action, 'saved_profile_baseline_unverified')
                    self.assertNotIn('backup_id', failure)
                    self.assertEqual(self.read_lists(), {**before, name: changed})
                    self.assertFalse(self.backups.exists())
                    (self.profile / name).write_bytes(before[name])

    def test_delayed_native_save_is_observed_and_its_bytes_are_backed_up(self):
        before = self.read_lists()
        self.edit_saved_choice('modlist.txt')
        settled = b'# pending native save fixture\n' + before['modlist.txt']
        waits = []

        def wait(predicate, milliseconds):
            waits.append(milliseconds)
            if len(waits) == 1:
                self.assertFalse(predicate())
                self.assertFalse(self.backups.exists())
                self.assertEqual(self.install_calls, [])
                (self.profile / 'modlist.txt').write_bytes(settled)
                return False  # The final read must observe a save made at the deadline.
            return predicate()

        self.ops.wait_until = wait
        result = self.execute('install_archive')
        self.assertTrue(result['installed'])
        self.assertEqual(waits[0], 5000)
        self.assertEqual(self.read_lists(self.backups / result['backup_id'] / 'saved-profile'),
                         {**before, 'modlist.txt': settled})

    def test_install_and_update_recheck_after_archive_work_without_overwriting_later_edit(self):
        before = self.read_lists()
        write_json = managed_operations.write_json
        for action in ('install_archive', 'update_archive'):
            with self.subTest(action=action):
                def write_and_edit(path, data):
                    write_json(path, data)
                    # The plan is recorded after archive preparation in both the pinned and fallback paths.
                    if path.name == 'archive-install-plan.json':
                        self.edit_saved_choice('plugins.txt')

                with patch.object(managed_operations, 'write_json', side_effect=write_and_edit):
                    failure = self.assert_preflight_refusal(action, 'saved_profile_changed_before_native_write')
                self.assertEqual(self.read_lists(self.backups / failure['backup_id'] / 'saved-profile'), before)
                self.assertEqual((self.profile / 'plugins.txt').read_bytes(),
                                 self.disabled_choice(before['plugins.txt'], 'plugins.txt'))
                (self.profile / 'plugins.txt').write_bytes(before['plugins.txt'])

    def test_remove_rechecks_saved_lists_after_target_verification(self):
        before = self.read_lists()
        run = self.ops.archive_verifier.run

        def verify_and_edit(*args, **kwargs):
            result = run(*args, **kwargs)
            self.edit_saved_choice('modlist.txt')
            return result

        with patch.object(self.ops.archive_verifier, 'run', side_effect=verify_and_edit):
            failure = self.assert_preflight_refusal('remove_mod', 'saved_profile_changed_before_native_write')
        backup = self.backups / failure['backup_id']
        self.assertFalse(failure['recovery_details']['payload_backup_created'])
        self.assertEqual(self.read_lists(backup / 'saved-profile'), before)
        self.assertFalse((backup / 'removed-mod').exists())
        self.assertEqual((self.profile / 'modlist.txt').read_bytes(), self.disabled_choice(before['modlist.txt'], 'modlist.txt'))

    @unittest.skipUnless(os.name == 'nt', 'Windows removal change notifications')
    def test_removal_watch_detects_source_edit_during_the_final_saved_list_check(self):
        seen = []
        source = self.root / 'mods/Disposable/options.ini'
        original = source.read_bytes()
        later = b'X' * len(original)
        before = self.read_lists()
        check = self.ops._require_routine_profile_files

        def check_and_edit(*args):
            check(*args)
            seen.append(True)
            if len(seen) == 2:
                stat = source.stat()
                source.write_bytes(later)
                os.utime(source, ns=(stat.st_atime_ns, stat.st_mtime_ns))

        with (patch.object(self.ops, '_require_routine_profile_files', side_effect=check_and_edit),
              patch.object(self.organizer.ml, 'removeMod', wraps=self.organizer.ml.removeMod) as remove,
              self.assertRaisesRegex(ValueError, 'changed during the final verification') as caught):
            self.execute('remove_mod')
        remove.assert_not_called()
        self.assertEqual(len(seen), 2)
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse(caught.exception.bridge_failure['recovery_details']['payload_backup_created'])
        backup = self.backups / caught.exception.bridge_failure['backup_id']
        self.assertFalse((backup / 'removed-mod').exists())
        self.assertEqual(source.read_bytes(), later)
        self.assertEqual(self.read_lists(), before)

    def test_matching_profile_lists_get_byte_exact_backups_for_all_three_actions(self):
        for action, result_key in (('install_archive', 'installed'), ('update_archive', 'update_activated'),
                                   ('remove_mod', 'removed')):
            with self.subTest(action=action):
                before = self.read_lists()
                if action == 'remove_mod':
                    self.removal_scope = capture_removal_scope(self.ops, 'Disposable')['revision']
                result = self.execute(action)
                self.assertTrue(result[result_key])
                self.assertEqual(self.read_lists(self.backups / result['backup_id'] / 'saved-profile'), before)

    def test_missing_saved_file_is_a_preflight_refusal(self):
        (self.profile / 'plugins.txt').unlink()
        failure = self.assert_preflight_refusal('install_archive', 'saved_profile_baseline_unverified')
        self.assertNotIn('backup_id', failure)
        self.assertFalse(self.backups.exists())

    def test_revocation_during_pending_native_save_never_creates_a_backup(self):
        baseline = (self.profile / 'modlist.txt').read_bytes()
        self.edit_saved_choice('modlist.txt')

        def denied():
            raise RuntimeError('Fixture revoked write access')

        def wait(predicate, _milliseconds):
            self.assertFalse(predicate())
            (self.profile / 'modlist.txt').write_bytes(baseline)
            self.ops.write_policy_guard = denied
            return predicate()

        self.ops.wait_until = wait
        failure = self.assert_preflight_refusal('install_archive', 'saved_profile_changed_before_native_write')
        self.assertIn('revoked write access', failure['message'])
        self.assertFalse(self.backups.exists())

    def test_profile_switch_during_pending_native_save_leaves_both_profiles_untouched(self):
        self.edit_saved_choice('modlist.txt')
        before = self.read_lists()
        other = self.root / 'other-profile'
        other.mkdir()
        for name, data in before.items():
            (other / name).write_bytes(b'# other profile\n' + data)
        before_other = self.read_lists(other)

        def wait(predicate, _milliseconds):
            self.assertFalse(predicate())
            self.organizer.profileName = lambda: 'Other profile'
            self.organizer.profilePath = lambda: str(other)
            return predicate()

        self.ops.wait_until = wait
        failure = self.assert_preflight_refusal('update_archive', 'saved_profile_baseline_unverified')
        self.assertIn('Profile changed', failure['message'])
        self.assertEqual(self.read_lists(), before)
        self.assertEqual(self.read_lists(other), before_other)
        self.assertFalse(self.backups.exists())

    def test_failed_saved_profile_copy_never_calls_native_removal(self):
        before = self.read_lists()
        with (patch('mo2_codex_bridge.operations.keep_profile_files', side_effect=OSError('Fixture backup failure')),
              patch.object(self.organizer.ml, 'removeMod', wraps=self.organizer.ml.removeMod) as remove,
              self.assertRaisesRegex(OSError, 'Fixture backup failure') as caught):
            self.execute('remove_mod')
        remove.assert_not_called()
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['phase'], 'backup')
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertIn('backup_id', failure)
        self.assertEqual(self.read_lists(), before)
