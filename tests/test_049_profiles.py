"""Verify shared rename approval at the last handoff using disposable saved lists."""
from contextlib import ExitStack
import json
import mmap
import os
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_native_rename_model as qt
import test_rc8_stage_identity as cases
from mo2_codex_bridge import mod_rename, native_rename_model, profile_usage


def fixture():
    return cases.fixture(cases.rename.RenameWorkerTests)


class SharedRenameTests(unittest.TestCase):
    def refuse(self, f, intervene, *, after_read=False):
        plan = f.preview()
        original = f.file_bytes(f.mods)
        approved = f.file_bytes(f.profiles)
        saved = []

        def policy():
            if list((f.ops.data / 'backups').glob('*/planned-change.json')):
                intervene()
                saved.append(f.file_bytes(f.profiles))

        f.ops.write_policy_guard = policy
        f.ops.refresh = Mock()
        with (patch(f.native_target, side_effect=f.fake_native_rename) as native,
              self.assertRaises((ValueError, RuntimeError, OSError)) as failed):
            f.apply(plan)
        native.assert_not_called()
        f.ops.refresh.assert_not_called()
        self.assertEqual(len(saved), 1)
        if not after_read:
            self.assertEqual(saved[0], f.file_bytes(f.profiles))
        self.assertEqual(original, f.file_bytes(f.mods))
        self.assertEqual(f.ml.order, ['A', 'B'])
        failure = failed.exception.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], False)
        backup = f.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(f.file_bytes(backup / 'saved-profiles'), approved)
        self.assertFalse((backup / 'result.json').exists())
        self.assertIs(json.loads((backup / 'error.json').read_bytes())['changes_may_have_occurred'], False)
        for path in approved:
            if (f.profiles / path).exists():
                (f.profiles / path).open('r+b').close()

    def test_completed_mapped_edits_at_policy_include_inactive_and_unaffected_lists(self):
        with fixture() as sample:
            paths = list(sample.file_bytes(sample.profiles))
        for relative in paths:
            with self.subTest(path=relative), fixture() as f:
                path = f.profiles / relative

                def edit():
                    original = path.stat()
                    cases.edit_mapping(path)
                    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                    self.assertEqual(mod_rename._signature(path.stat()), mod_rename._signature(original))

                self.refuse(f, edit)

    def test_new_profile_at_policy_is_never_passed_to_native_rename(self):
        with fixture() as f:
            def create():
                folder = f.profiles / 'Late'
                folder.mkdir()
                (folder / 'modlist.txt').write_bytes(b'+A\n')

            self.refuse(f, create)

    def test_new_or_missing_optional_list_at_policy_requires_new_approval(self):
        with fixture() as f:
            self.refuse(f, lambda: (f.unaffected / 'plugins.txt').write_bytes(b'# late\n'))
        with fixture() as f:
            self.refuse(f, (f.secondary / 'loadorder.txt').unlink)

    def test_new_profile_or_new_list_after_discovery_stops_before_native(self):
        for new_profile in (True, False):
            with self.subTest(profile=new_profile), fixture() as f, ExitStack() as stack:
                read = mod_rename.read_profile_files
                changes = []

                def intervene():
                    def inspect(folder, *args, **kwargs):
                        result = read(folder, *args, **kwargs)
                        if folder == f.unaffected and not changes:
                            if new_profile:
                                late = f.profiles / 'Late'
                                late.mkdir()
                                (late / 'modlist.txt').write_bytes(b'+A\n')
                            else:
                                (f.unaffected / 'plugins.txt').write_bytes(b'# new\n')
                            changes.append(f.file_bytes(f.profiles))
                        return result

                    stack.enter_context(patch.object(mod_rename, 'read_profile_files', inspect))

                self.refuse(f, intervene, after_read=True)
                self.assertEqual(changes, [f.file_bytes(f.profiles)])

    def test_open_writable_mapping_at_handoff_stops_and_releases_prior_lists(self):
        with fixture() as f, ExitStack() as stack:
            def hold():
                with (f.unaffected / 'modlist.txt').open('r+b') as out:
                    stack.enter_context(mmap.mmap(out.fileno(), 0, access=mmap.ACCESS_WRITE))

            self.refuse(f, hold)

    def test_unavailable_or_lost_membership_watch_never_authorizes_the_edit(self):
        for lost in (True, False):
            with self.subTest(lost=lost), fixture() as f:
                watch = Mock() if lost else None
                if lost:
                    watch.current.return_value = False
                with patch.object(profile_usage, '_open_watch', return_value=watch):
                    self.refuse(f, lambda: None)
                if lost:
                    watch.close.assert_called_once()

    def test_earlier_lists_protected_during_final_read_and_released_for_native(self):
        with fixture() as f:
            approved = f.file_bytes(f.profiles)
            plan = f.preview()
            read = mod_rename.read_profile_files
            checked = []
            at_handoff = False

            def policy():
                nonlocal at_handoff
                at_handoff = True
                f.ops.write_policy_guard = None

            def inspect(folder, *args, **kwargs):
                result = read(folder, *args, **kwargs)
                if at_handoff and folder == f.unaffected:
                    for name in approved:
                        with self.assertRaises(PermissionError):
                            (f.profiles / name).open('r+b').close()
                        checked.append(name)
                return result

            def commit(*args):
                nonlocal at_handoff
                at_handoff = False
                for name in approved:
                    (f.profiles / name).open('r+b').close()
                return f.fake_native_rename(*args)

            f.ops.write_policy_guard = lambda: setattr(f.ops, 'write_policy_guard', policy)
            with (patch.object(mod_rename, 'read_profile_files', inspect),
                  patch(f.native_target, side_effect=commit) as native):
                result = f.apply(plan)
            native.assert_called_once()
            self.assertCountEqual(checked, approved)
            self.assertEqual(result['verified_profiles'], ['Current', 'Secondary', 'Unrelated'])

    def test_full_inventory_holds_one_reader_per_list_and_releases_every_handle(self):
        with fixture() as f:
            before = f.ops.snapshot()
            for i in range(profile_usage.MAX_PROFILES - 3):
                (f.profiles / str(i)).mkdir()
            for folder in f.profiles.iterdir():
                for name in mod_rename.PROFILE_FILES:
                    (folder / name).touch(exist_ok=True)
            expected = f.file_bytes(f.profiles)
            self.assertEqual(len(expected), profile_usage.MAX_PROFILES * 3)
            with (patch.object(profile_usage, 'open_windows_file', wraps=profile_usage.open_windows_file) as opens,
                  profile_usage.pin_profile_inventory(f.profiles) as pins):
                observed = mod_rename.read_profiles(before, pins=pins)
                self.assertEqual({folder + '/' + name: data for folder, files in observed.items()
                                  for name, data in files.items()}, expected)
                self.assertCountEqual([call.args[0] for call in opens.call_args_list],
                                      [f.profiles / name for name in expected])
                with self.assertRaises(PermissionError):
                    (f.profiles / '0/modlist.txt').open('r+b').close()
            for name in expected:
                (f.profiles / name).open('r+b').close()

    def test_hardlink_metadata_is_refused_before_any_list_content_read(self):
        with fixture() as f:
            path = f.secondary / 'modlist.txt'
            check = profile_usage._safe_stat

            def linked(item, **kwargs):
                return SimpleNamespace(st_nlink=2) if item == path else check(item, **kwargs)

            with (patch.object(profile_usage, '_safe_stat', linked),
                  patch.object(profile_usage, 'open_windows_file', wraps=profile_usage.open_windows_file) as opens):
                self.assertFalse(f.ops.dispatch('profiles', {})['discovery']['complete'])
                self.assertFalse(f.ops.dispatch('mod_profile_usage', {'mod': 'A'})['saved_usage_complete'])
                with self.assertRaisesRegex(ValueError, 'hard links'):
                    f.preview()
                self.assertNotIn(path, [call.args[0] for call in opens.call_args_list])

    def test_missing_and_unsafe_profiles_leave_reports_partial_and_rename_blocked(self):
        for invalid_name in ('Invalid', ' Untrimmed'):
            with self.subTest(name=invalid_name), fixture() as f:
                invalid = f.profiles / invalid_name
                invalid.mkdir()
                if invalid_name.startswith(' '):
                    (invalid / 'modlist.txt').write_bytes(b'+A\n')
                self.assertFalse(f.ops.dispatch('profiles', {})['discovery']['complete'])
                usage = f.ops.dispatch('mod_profile_usage', {'mod': 'A'})
                self.assertFalse(usage['saved_usage_complete'])
                self.assertEqual(usage['removal_scope']['status'], 'unavailable')
                with self.assertRaises(ValueError):
                    f.preview()

    def test_final_qt_lookup_cannot_change_membership_or_an_inactive_list(self):
        for mode in ('new', 'edited', 'unchanged', 'stale'):
            with self.subTest(mode=mode), fixture() as f, cases.fixture(qt.NativeRenameModelTests) as window:
                plan = f.preview()
                model = window.model
                model.names = list(f.ml.allMods())
                original = f.file_bytes(f.mods)
                file = f.secondary / 'plugins.txt'
                changed = file.read_bytes().replace(b'Child', b'Other')

                def flags(index):
                    if mode == 'new':
                        late = f.profiles / 'Late'
                        late.mkdir()
                        (late / 'modlist.txt').write_bytes(b'-A\n')
                    if mode == 'edited':
                        file.write_bytes(changed)
                    return 0 if mode == 'stale' else model.flag_value

                def set_data(index, name, role):
                    self.assertEqual((index.row(), name, role), (0, f.new_name, qt.Role.EditRole))
                    return f.fake_native_rename(f.organizer, f.old_name, name)

                model.flags = flags
                model.setData = Mock(side_effect=set_data)
                with patch.object(mod_rename, 'rename_in_mod_model', native_rename_model.rename_in_mod_model):
                    if mode == 'unchanged':
                        self.assertTrue(f.apply(plan)['changed'])
                        model.setData.assert_called_once()
                    else:
                        with self.assertRaises((ValueError, RuntimeError)) as rejected:
                            f.apply(plan)
                        model.setData.assert_not_called()
                        self.assertIs(rejected.exception.bridge_failure['changes_may_have_occurred'], False)
                        self.assertEqual(original, f.file_bytes(f.mods))
                        if mode == 'edited':
                            self.assertEqual(file.read_bytes(), changed)
                        if mode == 'new':
                            self.assertEqual((f.profiles / 'Late/modlist.txt').read_bytes(), b'-A\n')

    def test_directory_and_entry_caps_are_shared_without_permitting_partial_rename(self):
        for cap in ('MAX_PROFILES', 'MAX_PROFILE_ENTRIES'):
            with self.subTest(cap=cap), fixture() as f, patch.object(profile_usage, cap, 2):
                self.assertFalse(f.ops.dispatch('profiles', {})['discovery']['complete'])
                with self.assertRaises(ValueError):
                    f.preview()
