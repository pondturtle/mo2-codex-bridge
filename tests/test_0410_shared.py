"""Shared file safety at the removal and rename boundaries, on synthetic data only."""
from contextlib import contextmanager
import os
import unittest
from unittest.mock import Mock, patch

import test_049_profiles as rename
import test_profile_usage as usage
import test_rc7_mutation_removal as removal
import test_rc8_stage_identity as cases
from mo2_codex_bridge import managed_operations, mod_rename, profile_usage, removal_target


class OtherProfileTests(unittest.TestCase):
    def test_complete_live_report_does_not_clear_other_profiles_dependencies(self):
        with cases.fixture(usage.ProfileUsageTests) as f:
            # Only Other has the dependent enabled. Never construct or switch
            # to that profile to infer a second live plugin graph.
            f.o.pl.active.remove('Dep.esp')
            path = f.saved('Other', b'+A\n+OtherMod\n')
            (path.parent / 'plugins.txt').write_bytes(b'*A.esp\n*Dep.esp\n')
            f.saved('Absent', b'+OtherMod\n')
            with patch.object(profile_usage, '_read_saved', wraps=profile_usage._read_saved) as reads:
                report = f.report()
            self.assertCountEqual([c.args[0] for c in reads.call_args_list],
                                  [p / 'modlist.txt' for p in f.o.profile_root.iterdir()])
            self.assertTrue(report['saved_usage_complete'])
            live = report['current_active_plugins']
            self.assertEqual(live['status'], 'complete')
            self.assertEqual(live['provided_by_mod'][0]['active_dependents'], [])
            scope = report['removal_scope']
            notice = scope['other_profiles']
            self.assertEqual(notice['saved_enabled_count'], 1)
            self.assertEqual(notice['plugin_dependencies'], 'unchecked')
            self.assertIn('removal', notice['warning'].lower())
            self.assertEqual(scope, profile_usage.capture_removal_scope(f.ops, 'A'))
            f.saved('Other', b'-A\n+OtherMod\n')
            updated = f.report()['removal_scope']
            self.assertEqual(updated['other_profiles']['saved_enabled_count'], 0)
            self.assertEqual(updated['other_profiles']['plugin_dependencies'], 'unchecked')
            self.assertNotEqual(scope['revision'], updated['revision'])

    def test_batch_keeps_shared_warning_and_no_approval(self):
        with cases.fixture(usage.ProfileUsageTests) as f:
            report = profile_usage.report_mod_profile_usage(f.ops, {'mods': ['A', 'OtherMod']})
            self.assertIn('dependencies', report['scope'])
            self.assertTrue(all('removal_scope' not in row for row in report['results']))
            f.saved('Malformed', b'+A\n-A\n')
            self.assertEqual(f.report()['removal_scope']['status'], 'unavailable')

    def test_single_profile_has_no_other_profile_warning(self):
        with cases.fixture(usage.ProfileUsageTests) as f:
            other = f.o.profile_root / 'Other'
            (other / 'modlist.txt').unlink()
            other.rmdir()
            self.assertNotIn('other_profiles', f.report()['removal_scope'])


class SeparatorTests(unittest.TestCase):
    def test_file_added_at_last_stage_transition_survives_without_native_call(self):
        with cases.fixture(removal.SeparatorOutcomeTests) as f:
            step = managed_operations._Change.step

            def intervene(change, stage, **options):
                step(change, stage, **options)
                if stage == 'native-remove':
                    f.marker.write_bytes(b'late')

            with patch.object(managed_operations._Change, 'step', intervene):
                failure = f.request('failed', 0)['failure']
            self.assertFalse(failure['changes_may_have_occurred'])
            self.assertEqual(f.marker.read_bytes(), b'late')
            f.assert_survives()

    def test_file_added_as_separator_pin_closes_stops_before_removal(self):
        with cases.fixture(removal.SeparatorOutcomeTests) as f:
            pin = removal_target.pin_directory

            @contextmanager
            def inject(path, **options):
                with pin(path, **options) as stable:
                    yield stable
                if path == f.folder:
                    f.marker.write_bytes(b'late')

            with patch.object(removal_target, 'pin_directory', inject):
                failure = f.request('failed', 0)['failure']
            self.assertFalse(failure['changes_may_have_occurred'])
            self.assertEqual(f.marker.read_bytes(), b'late')
            f.assert_survives()

    @unittest.skipUnless(os.name == 'nt', 'Windows directory identity')
    def test_ancestor_still_pinned_when_native_can_remove_target(self):
        with cases.fixture(removal.SeparatorOutcomeTests) as f:
            remove = f.ml.removeMod
            parent = f.folder.parent
            alternate = parent.with_name('MovedMods')
            observed = []

            def native(mod):
                try:
                    parent.rename(alternate)
                except PermissionError:
                    observed.append('protected')
                else:
                    alternate.rename(parent)
                    observed.append('unprotected')
                return remove(mod)

            with patch.object(f.ml, 'removeMod', native):
                f.request('done', 1)
            self.assertEqual(observed, ['protected'])
            self.assertFalse(f.folder.exists())
            parent.rename(alternate)
            alternate.rename(parent)


class RenameCompletionTests(unittest.TestCase):
    def test_final_policy_cannot_replace_empty_source_or_occupy_destination(self):
        for swap in (True, False):
            with self.subTest(swap=swap), rename.fixture() as f:
                folder = f.mods / 'B'
                (folder / 'other.txt').unlink()
                f.intent['mod'] = 'B'
                action = f.preview()
                approved = f.file_bytes(f.profiles)
                parked = folder.with_name('Away')
                changed = []

                def inject():
                    if not changed and list((f.ops.data / 'backups').glob('*/planned-change.json')):
                        if swap:
                            folder.rename(parked)
                            folder.mkdir()
                        else:
                            f.destination.mkdir()
                        changed.append(True)

                f.ops.write_policy_guard = inject
                with (patch(f.native_target, return_value=None) as native,
                      self.assertRaises((ValueError, RuntimeError)) as caught):
                    f.apply(action)
                self.assertEqual(changed, [True])
                native.assert_not_called()
                self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
                self.assertEqual(approved, f.file_bytes(f.profiles))
                self.assertTrue(folder.is_dir())
                self.assertEqual(parked.exists(), swap)
                self.assertEqual(f.destination.exists(), not swap)

    @unittest.skipUnless(os.name == 'nt', 'Windows writer sharing')
    def test_saved_files_remain_protected_during_final_tree_check(self):
        with rename.fixture() as f:
            action = f.preview()
            original = mod_rename.mod_tree
            f.ops.refresh = Mock(wraps=f.ops.refresh)
            attempted = []
            targets = [f.current / 'plugins.txt', f.secondary / 'modlist.txt', f.unaffected / 'modlist.txt']

            def check(folder, destination, **kwargs):
                if f.ops.refresh.called and folder == f.destination and kwargs.get('include_hash') is False:
                    for target in targets:
                        try:
                            with target.open('ab') as stream:
                                stream.write(b'# during verification\n')
                        except PermissionError:
                            attempted.append(target)
                return original(folder, destination, **kwargs)

            with patch(f.native_target, side_effect=f.fake_native_rename), patch.object(mod_rename, 'mod_tree', check):
                result = f.apply(action)
            self.assertTrue(result['changed'])
            self.assertCountEqual(attempted, targets)
            for path in targets:
                path.open('r+b').close()

    def test_new_profile_at_final_tree_check_is_uncertain_with_backup(self):
        with rename.fixture() as f:
            action = f.preview()
            original = mod_rename.mod_tree
            f.ops.refresh = Mock(wraps=f.ops.refresh)
            late = f.profiles / 'Late'
            approved = f.file_bytes(f.profiles)

            def check(folder, destination, **kwargs):
                if f.ops.refresh.called and folder == f.destination and kwargs.get('include_hash') is False:
                    late.mkdir()
                    (late / 'modlist.txt').write_bytes(b'+A\n')
                return original(folder, destination, **kwargs)

            with (patch(f.native_target, side_effect=f.fake_native_rename) as native,
                  patch.object(mod_rename, 'mod_tree', check),
                  self.assertRaises((ValueError, RuntimeError)) as caught):
                f.apply(action)
            native.assert_called_once()
            self.assertEqual((late / 'modlist.txt').read_bytes(), b'+A\n')
            f.assert_uncertain_result(caught.exception)
            backup = f.ops.data / 'backups' / caught.exception.bridge_failure['backup_id']
            self.assertEqual(f.file_bytes(backup / 'saved-profiles'), approved)
            for name in approved:
                (f.profiles / name).open('r+b').close()
