"""Exercise metadata-only native removal through disposable MO2 fixtures."""

import json
import os
from pathlib import Path
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch

from mo2_codex_bridge import removal_target
from mo2_codex_bridge.profile_usage import capture_removal_scope
from test_operation_fixes import OperationFixture


class MetadataRemovalTests(OperationFixture):
    def setUp(self):
        super().setUp()
        old_profile = self.root / 'profile'
        profile_root = self.root / 'profiles'
        profile_root.mkdir()
        self.active_profile = profile_root / 'Test'
        old_profile.rename(self.active_profile)
        self.organizer.profilePath = lambda: str(self.active_profile)
        self.organizer.ml.profile = self.active_profile
        self.organizer.pl.profile = self.active_profile
        mod = self.organizer.createMod('Disposable')
        self.organizer.ml.setActive('Disposable', True)
        self.refresh()
        self.organizer.pl.write_files()
        self.folder = Path(mod.absolutePath())
        self.other_profile = profile_root / 'Other'
        self.other_profile.mkdir()
        self.other_list = self.other_profile / 'modlist.txt'
        self.other_list.write_bytes(b'-Disposable\n')
        self.removal_allowed = True

        def require_removal():
            if not self.removal_allowed:
                raise ValueError('Permanent mod removal is disabled')

        self.ops.check_removal_policy = require_removal
        self.scope = capture_removal_scope(self.ops, 'Disposable')['revision']

    def remove(self, **overrides):
        return self.change('remove_mod', **{'mod': 'Disposable', 'acknowledge_shared_folder': True,
                                           'expected_removal_scope': self.scope, **overrides})

    def assert_metadata_only(self, backup_id):
        backup = self.ops.data / 'backups' / backup_id
        self.assertEqual({path.name for path in backup.iterdir()} - {'job.json', 'result.json', 'error.json'},
                         {'before.json', 'saved-profile', 'removal-intent.json'})
        self.assertLess(sum(path.stat().st_size for path in backup.rglob('*') if path.is_file()), 200_000)
        intent = json.loads((backup / 'removal-intent.json').read_bytes())
        self.assertIs(intent['payload_backup_created'], False)
        self.assertIs(intent['restoring_mod_files_requires_user_backup'], True)
        self.assertEqual(intent['scope']['revision'], self.scope)

    def test_allowed_removal_never_opens_payload_and_keeps_small_records(self):
        payload = self.folder / 'ordinary.asset'
        payload.write_bytes(b'Only metadata should be inspected before the native removal')
        real_open = Path.open

        def forbid_payload_read(path, *args, **kwargs):
            self.assertNotEqual(path, payload, 'Bridge attempted to open a mod payload file')
            return real_open(path, *args, **kwargs)

        with patch.object(Path, 'open', forbid_payload_read):
            result = self.remove()
        self.assertIs(result['removed'], True)
        self.assertIs(result['payload_backup_created'], False)
        self.assertIs(result['restoring_mod_files_requires_user_backup'], True)
        self.assertEqual(result['approved_removal_scope'], self.scope)
        self.assertFalse(self.folder.exists())
        self.assertEqual(self.other_list.read_bytes(), b'-Disposable\n')
        self.assert_metadata_only(result['backup_id'])

    def test_unapproved_or_changed_scope_refuses_before_native_removal(self):
        baseline = (self.active_profile / 'modlist.txt').read_bytes()
        with patch.object(self.organizer.ml, 'removeMod') as remove:
            with self.assertRaisesRegex(ValueError, 'supply its approved removal_scope.revision'):
                self.remove(expected_removal_scope=None)
            self.other_list.write_bytes(b'+Disposable\n')
            with self.assertRaisesRegex(ValueError, 'Removal scope changed or was not supplied'):
                self.remove()
            remove.assert_not_called()
        self.assertTrue(self.folder.exists())
        self.assertEqual((self.active_profile / 'modlist.txt').read_bytes(), baseline)

    def test_rechecks_off_profile_usage_after_worker_before_native_removal(self):
        run = self.ops.archive_verifier.run

        def changed_usage(*args, **kwargs):
            result = run(*args, **kwargs)
            self.other_list.write_bytes(b'+Disposable\n')
            return result

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=changed_usage),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'Removal scope changed before native removal') as refused):
            self.remove()
        remove.assert_not_called()
        self.assertFalse(refused.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.folder.exists())

    def test_late_permission_revocation_refuses_before_native_removal(self):
        run = self.ops.archive_verifier.run

        def revoked(*args, **kwargs):
            result = run(*args, **kwargs)
            self.removal_allowed = False
            return result

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=revoked),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'Permanent mod removal is disabled') as refused):
            self.remove()
        remove.assert_not_called()
        self.assertTrue(self.folder.exists())
        self.assertFalse(refused.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_metadata_only(refused.exception.bridge_failure['backup_id'])

    def test_native_error_after_removal_retains_metadata_and_reports_possible_changes(self):
        native_remove = self.organizer.ml.removeMod

        def partial(mod):
            native_remove(mod)
            raise OSError('fixture failure after the native removal')

        with (patch.object(self.organizer.ml, 'removeMod', side_effect=partial),
              self.assertRaisesRegex(OSError, 'failure after') as failed):
            self.remove()
        failure = failed.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])
        self.assert_metadata_only(failure['backup_id'])
        self.assertFalse(self.folder.exists())

    def test_nested_hardlink_refuses_and_preserves_outside_file(self):
        protected = self.root / 'outside.asset'
        protected.write_bytes(b'Never touch this fixture sentinel')
        nested = self.folder / 'nested'
        nested.mkdir()
        os.link(protected, nested / 'linked.asset')
        with (patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'Linked or nonregular files')):
            self.remove()
        remove.assert_not_called()
        self.assertEqual(protected.read_bytes(), b'Never touch this fixture sentinel')

    @skipUnless(os.name == 'nt', 'Directory junction creation is Windows-specific')
    def test_nested_junction_refuses_without_entering_outside_directory(self):
        import _winapi

        protected = self.root / 'outside'
        protected.mkdir()
        sentinel = protected / 'safety.asset'
        sentinel.write_bytes(b'Protected fixture content')
        _winapi.CreateJunction(str(protected), str(self.folder / 'linked-directory'))
        real_scan = os.scandir

        def guarded_scan(path):
            self.assertNotEqual(Path(path), self.folder / 'linked-directory')
            return real_scan(path)

        with (patch.object(os, 'scandir', side_effect=guarded_scan),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'Links or unverifiable entries')):
            self.remove()
        remove.assert_not_called()
        self.assertEqual(sentinel.read_bytes(), b'Protected fixture content')

    def test_bounded_metadata_walk_refuses_without_native_removal(self):
        for name in ('asset1', 'asset2'):
            (self.folder / name).write_bytes(b'fixture')
        with (patch.object(removal_target, '_MAX_ENTRIES', 1),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'metadata verification budget') as refused):
            self.remove()
        remove.assert_not_called()
        self.assertFalse(refused.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.folder.exists())

    def test_missing_worker_evidence_never_reaches_native_removal(self):
        with (patch.object(self.ops.archive_verifier, 'run', return_value=None),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'did not return matching evidence') as refused):
            self.remove()
        remove.assert_not_called()
        self.assertFalse(refused.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.folder.exists())

    @skipUnless(os.name == 'nt', 'Directory handoff pin is Windows-specific')
    def test_target_directory_cannot_be_renamed_during_worker(self):
        run = self.ops.archive_verifier.run
        substitute = self.folder.with_name('Substitute')

        def try_to_replace_target(*args, **kwargs):
            with self.assertRaises(PermissionError):
                self.folder.rename(substitute)
            return run(*args, **kwargs)

        with patch.object(self.ops.archive_verifier, 'run', side_effect=try_to_replace_target):
            result = self.remove()
        self.assertTrue(result['removed'])
        self.assertFalse(substitute.exists())

    @skipUnless(os.name == 'nt', 'Native handoff change notification is Windows-specific')
    def test_native_watch_rejects_late_same_size_timestamp_restored_edit(self):
        payload = self.folder / 'same-size.bin'
        payload.write_bytes(b'old')
        original_info = payload.stat()
        run = self.ops.archive_verifier.run
        watch_type = removal_target._TreeWatch
        opened = []

        def observe(*args, **kwargs):
            opened.append(watch_type(*args, **kwargs))
            return opened[-1]

        def late_edit(*args, **kwargs):
            result = run(*args, **kwargs)
            payload.write_bytes(b'new')
            os.utime(payload, ns=(original_info.st_atime_ns, original_info.st_mtime_ns))
            deadline = monotonic() + 1
            while opened[-1].current() and monotonic() < deadline:
                sleep(0.005)
            self.assertFalse(opened[-1].current(), 'The real NTFS notification never arrived')
            return result

        with (patch.object(removal_target, '_TreeWatch', side_effect=observe),
              patch.object(self.ops.archive_verifier, 'run', side_effect=late_edit),
              patch.object(self.organizer.ml, 'removeMod') as remove,
              self.assertRaisesRegex(ValueError, 'changed during the final verification')):
            self.remove()
        remove.assert_not_called()
        self.assertEqual(payload.read_bytes(), b'new')
        self.assertTrue(all(watch._handle is None for watch in opened))
