"""Verify bounded rename worker, NTFS reuse and interrupted-handoff safety."""
import hashlib
import os
import threading
import time
import unittest
from pathlib import PureWindowsPath
from unittest.mock import Mock, patch

from mo2_codex_bridge import mod_rename
from mo2_codex_bridge.archive_worker import ArchiveVerifier
import test_planned_mod_rename


class RenameWorkerTests(unittest.TestCase):
    setUp_base = test_planned_mod_rename.PlannedModRenameTests.setUp_base
    setUp = test_planned_mod_rename.PlannedModRenameTests.setUp
    tearDown = test_planned_mod_rename.PlannedModRenameTests.tearDown
    native_target = test_planned_mod_rename.PlannedModRenameTests.native_target
    preview = test_planned_mod_rename.PlannedModRenameTests.preview
    apply_params = test_planned_mod_rename.PlannedModRenameTests.apply_params
    apply = test_planned_mod_rename.PlannedModRenameTests.apply
    rename_rows = staticmethod(test_planned_mod_rename.PlannedModRenameTests.rename_rows)
    fake_native_rename = test_planned_mod_rename.PlannedModRenameTests.fake_native_rename
    file_bytes = staticmethod(test_planned_mod_rename.PlannedModRenameTests.file_bytes)
    assert_preflight_failure = test_planned_mod_rename.PlannedModRenameTests.assert_preflight_failure
    assert_uncertain_result = test_planned_mod_rename.PlannedModRenameTests.assert_uncertain_result

    def worker(self, during_wait=lambda: None):
        def wait(predicate, _milliseconds):
            during_wait()
            deadline = time.monotonic() + 10
            while not predicate() and time.monotonic() < deadline:
                time.sleep(0.001)
            return predicate()

        self.ops.archive_verifier = ArchiveVerifier(wait)
        self.addCleanup(self.ops.archive_verifier.close)

    @staticmethod
    def rewrite(path):
        before = path.stat()
        path.write_bytes(b"[Fixture]\r\nKey=Other\r\n")
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        assert (after.st_ino, after.st_mtime_ns, after.st_size) == (
            before.st_ino, before.st_mtime_ns, before.st_size)

    @unittest.skipUnless(os.name == 'nt', 'Requires Windows UNC pathname handling')
    def test_unc_path_uses_ordinary_full_hash_without_download_handle(self):
        target = self.original / 'Child.esp'

        class UNCSpelling:
            # Model only the path capability branch while reading the local
            # fixture. No Windows network path is opened by this test.
            anchor = PureWindowsPath('//fake-server/fake-share/').anchor

            def __fspath__(self):
                return str(target)

            def lstat(self):
                return target.lstat()

        with patch.object(mod_rename, '_read_handle') as local_handle:
            checksum, identity = mod_rename._hash_mod_file(UNCSpelling(), target.lstat(), None, False)
        local_handle.assert_not_called()
        self.assertEqual(checksum, hashlib.sha256(target.read_bytes()).hexdigest())
        self.assertIsNone(identity)

    def test_same_size_restored_timestamp_after_preview_refuses_before_native(self):
        plan = self.preview()
        self.rewrite(self.original / 'nested/settings.ini')
        profiles, files = self.file_bytes(self.profiles), self.file_bytes(self.mods)
        with patch(self.native_target) as native, self.assertRaisesRegex(ValueError, 'preview is stale') as failure:
            self.apply(plan)
        native.assert_not_called()
        self.assert_preflight_failure(failure.exception, profiles, files)

    @unittest.skipUnless(os.name == 'nt', 'Requires native Windows file change evidence')
    def test_unchanged_ntfs_rename_hashes_only_on_the_worker_and_reuses_after_move(self):
        owner = threading.get_ident()
        observations = []
        scan = mod_rename._hash_mod_file
        payload = self.original / 'nested/fixture.bin'
        payload.write_bytes(b'x' * 2 * 1024**2)
        original = self.file_bytes(self.original)
        profiles = self.file_bytes(self.profiles)
        self.worker()

        def observed_scan(child, before, cancelled, capture_identity):
            self.assertNotEqual(threading.get_ident(), owner)
            observations.append((child, before.st_size))
            return scan(child, before, cancelled, capture_identity)

        with (patch.object(mod_rename, '_hash_mod_file', side_effect=observed_scan),
              patch(self.native_target, side_effect=self.fake_native_rename) as native):
            result = self.apply(self.preview())
        native.assert_called_once()
        self.assertTrue(result['plugin_state_verified'])
        self.assertEqual(len(observations), len(original) * 2)
        self.assertEqual(sum(size for _, size in observations), 2 * sum(map(len, original.values())))
        self.assertTrue(all(path.is_relative_to(self.original) for path, _ in observations))
        self.assertEqual(self.file_bytes(self.destination), original)
        self.assertEqual(self.file_bytes(self.profiles), {
            path: self.rename_rows(data, self.old_name, self.new_name)
            if path.endswith('/modlist.txt') else data for path, data in profiles.items()})

    @unittest.skipUnless(os.name == 'nt', 'Requires native Windows file change evidence')
    def test_late_write_after_rehash_and_before_native_invalidates_plan(self):
        plan = self.preview()
        path = self.original / 'nested/settings.ini'
        write_json = mod_rename.write_json

        def write_and_change(target, record):
            write_json(target, record)
            if target.name == 'planned-change.json':
                self.rewrite(path)

        with (patch.object(mod_rename, 'write_json', side_effect=write_and_change),
              patch(self.native_target) as native, self.assertRaisesRegex(ValueError, 'before the native rename') as failure):
            self.apply(plan)
        native.assert_not_called()
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.original.exists())
        self.assertFalse(self.destination.exists())

    def test_content_changed_inside_native_rename_is_not_verified(self):
        plan = self.preview()

        def mutate(*args):
            result = self.fake_native_rename(*args)
            self.rewrite(self.destination / 'nested/settings.ini')
            return result

        with (patch(self.native_target, side_effect=mutate),
              self.assertRaisesRegex(RuntimeError, 'Mod contents differ after') as failure):
            self.apply(plan)
        self.assert_uncertain_result(failure.exception)

    @unittest.skipUnless(os.name == 'nt', 'Requires native Windows file change evidence')
    def test_watch_catches_same_size_change_during_refresh_even_if_leaf_signature_aliases(self):
        plan = self.preview()
        expected_path = self.original / 'nested/settings.ini'
        signature = mod_rename.pinned_path_change_signature
        plausible_alias = signature(expected_path, download=True)

        def alias(path, **options):
            return plausible_alias if path.name == expected_path.name else signature(path, **options)

        self.ops.refresh = lambda: self.rewrite(self.destination / 'nested/settings.ini')
        with (patch.object(mod_rename, 'pinned_path_change_signature', side_effect=alias),
              patch(self.native_target, side_effect=self.fake_native_rename),
              self.assertRaisesRegex(RuntimeError, 'waiting for saved profile verification') as failure):
            self.apply(plan)
        self.assert_uncertain_result(failure.exception)

    def test_unavailable_change_monitor_rehashes_after_refresh_and_detects_change(self):
        self.worker()
        self.ops.refresh = lambda: self.rewrite(self.destination / 'nested/settings.ini')
        with (patch.object(mod_rename, '_watch_rename_tree', return_value=None),
              patch(self.native_target, side_effect=self.fake_native_rename),
              self.assertRaisesRegex(RuntimeError, 'waiting for saved profile verification') as failure):
            self.apply(self.preview())
        self.assert_uncertain_result(failure.exception)

    def test_permission_lost_during_preflight_worker_wait_refuses_before_backup(self):
        plan = self.preview()
        profiles, files = self.file_bytes(self.profiles), self.file_bytes(self.mods)

        def revoke():
            def refused():
                raise RuntimeError('Test revoked write permission')
            self.ops.write_policy_guard = refused

        self.worker(revoke)
        with (patch(self.native_target) as native,
              self.assertRaisesRegex(RuntimeError, 'revoked write permission') as failure):
            self.apply(plan)
        native.assert_not_called()
        self.assert_preflight_failure(failure.exception, profiles, files)
        self.assertIsNone(self.ops.disk_work.priority_action)

    def test_permission_lost_during_postrename_worker_wait_refuses_before_refresh(self):
        plan = self.preview()

        def revoke_after_move():
            if self.destination.is_dir():
                def refused():
                    raise RuntimeError('Test revoked write permission')
                self.ops.write_policy_guard = refused

        self.worker(revoke_after_move)
        self.ops.refresh = Mock()
        with (patch.object(mod_rename, '_watch_rename_tree', return_value=None),
              patch(self.native_target, side_effect=self.fake_native_rename) as native,
              self.assertRaisesRegex(RuntimeError, 'revoked write permission') as failure):
            self.apply(plan)
        native.assert_called_once()
        self.ops.refresh.assert_not_called()
        self.assert_uncertain_result(failure.exception)
        self.assertIsNone(self.ops.disk_work.priority_action)

