"""Verify asynchronous removal backup with exact, disposable local evidence."""

import errno
import json
import os
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import mock

import test_operation_fixes as fixtures
from mo2_codex_bridge import archive_worker, removal_backup
from mo2_codex_bridge.common import digest


class RemovalBackupWorkerTests(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.folder, self.original_lists = self.make_disposable()
        self.verifier = archive_worker.ArchiveVerifier(self.wait_for_worker)
        self.addCleanup(self.verifier.close)
        self.ops.archive_verifier = self.verifier

    def wait_for_worker(self, ready, milliseconds):
        deadline = monotonic() + min(milliseconds / 1000, 10)
        while not ready() and monotonic() < deadline:
            sleep(0.001)
        return ready()

    def remove(self):
        return self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)

    def rejected(self, error, message):
        native = self.organizer.ml.removeMod
        with (mock.patch.object(self.organizer.ml, 'removeMod', wraps=native) as mocked_native,
              self.assertRaisesRegex(error, message) as caught):
            self.remove()
        mocked_native.assert_not_called()
        self.assertTrue(self.folder.is_dir())
        failure = caught.exception.bridge_failure
        self.assertFalse(failure['changes_may_have_occurred'])
        return self.ops.data / 'backups' / failure['backup_id'], failure['recovery_details']

    def after_backup(self, action):
        run = self.verifier.run

        def run_then_change(task, root, backup, *args, **kwargs):
            result = run(task, root, backup, *args, **kwargs)
            action(root, backup)
            return result

        return mock.patch.object(self.verifier, 'run', side_effect=run_then_change)

    def rewrite_preserving_timestamp(self, path):
        before = path.stat()
        path.write_bytes(b'X' * before.st_size)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_hash_and_native_copy_run_off_gui_and_use_exact_receipt(self):
        gui_thread = get_ident()
        hash_threads, copy_threads, native_threads, phases = [], [], [], []
        native = self.organizer.ml.removeMod
        hash_file, copy_file = removal_backup._digest_file, removal_backup._copy_file

        def record_hash(*args):
            hash_threads.append(get_ident())
            return hash_file(*args)

        def record_copy(*args):
            copy_threads.append(get_ident())
            return copy_file(*args)

        def record_native(*args):
            native_threads.append(get_ident())
            return native(*args)

        self.ops.report_job_phase = phases.append
        sub = self.folder / 'nested'
        sub.mkdir()
        (sub / 'empty folder').mkdir()
        (sub / 'empty.bin').touch()
        payload = b'texture fixture' * (2 * 1024 * 1024 // 15)
        (sub / 'texture.bin').write_bytes(payload)
        if os.name == 'nt':
            with open(str(sub / 'texture.bin') + ':bridge-fixture', 'xb') as stream:
                stream.write(b'alternate recovery data')
        with (mock.patch.object(removal_backup, '_digest_file', side_effect=record_hash),
              mock.patch.object(removal_backup, '_copy_file', side_effect=record_copy),
              mock.patch.object(self.organizer.ml, 'removeMod', side_effect=record_native)):
            result = self.remove()

        self.assertFalse(self.folder.exists())
        self.assertEqual(len(copy_threads), 4)
        self.assertEqual(len(hash_threads), 8)
        self.assertEqual(len(set(copy_threads + hash_threads)), 1)
        self.assertNotIn(gui_thread, hash_threads + copy_threads)
        self.assertEqual(native_threads, [gui_thread])
        self.assertEqual(phases, ['preserving-removal-backup', 'rechecking-removal-backup',
                                  'removing-mod', 'refreshing-after-removal', 'verifying-removal-saved-state'])
        copy = Path(result['mod_files_backup'])
        receipt = json.loads((copy.parent / 'removed-mod.json').read_bytes())
        self.assertEqual(receipt['payload']['directories'], ['nested', 'nested/empty folder'])
        files = {item['path']: item for item in receipt['payload']['files']}
        self.assertEqual(files['nested/texture.bin'], {'path': 'nested/texture.bin', 'bytes': len(payload),
                                                       'sha256': digest(payload)})
        self.assertEqual(files['nested/empty.bin']['sha256'], digest(b''))
        self.assertEqual((copy / 'nested/texture.bin').read_bytes(), payload)
        self.assertEqual(receipt['bytes'], sum(item['bytes'] for item in files.values()))
        if os.name == 'nt':
            with open(str(copy / 'nested/texture.bin') + ':bridge-fixture', 'rb') as stream:
                self.assertEqual(stream.read(), b'alternate recovery data')

    def test_source_revision_inside_worker_wait_refuses_remove(self):
        with self.after_backup(lambda *_: setattr(self.organizer, 'profileName', lambda: 'other test')):
            _, details = self.rejected(RuntimeError, 'Profile or instance changed')
        self.assertNotIn('removal_backup_verified', details)

    def test_permission_revocation_after_worker_preserves_verified_backup(self):
        def revoke(*_):
            def refuse():
                raise RuntimeError('Fixture revoked write permission')
            self.ops.write_policy_guard = refuse

        with self.after_backup(revoke):
            backup, details = self.rejected(RuntimeError, 'revoked write permission')
        self.assertTrue(details['removal_backup_verified'])
        self.assertTrue((backup / 'removed-mod.json').is_file())

    def test_source_rewrite_with_same_size_and_mtime_is_rejected(self):
        with self.after_backup(lambda root, _: self.rewrite_preserving_timestamp(root / 'options.ini')):
            _, details = self.rejected(ValueError, 'changed before native removal')
        self.assertNotIn('removal_backup_verified', details)

    def test_backup_rewrite_with_same_size_and_mtime_is_rejected(self):
        def rewrite(_, backup):
            self.rewrite_preserving_timestamp(backup / 'removed-mod/options.ini')

        with self.after_backup(rewrite):
            _, details = self.rejected(ValueError, 'changed before native removal')
        self.assertNotIn('removal_backup_verified', details)

    def test_late_write_to_an_already_checked_source_file_is_rejected(self):
        recheck = removal_backup.path_change_signature

        def edit_after_source_check(path, **kwargs):
            signature = recheck(path, **kwargs)
            if path == self.folder / 'options.ini':
                self.rewrite_preserving_timestamp(path)
            return signature

        with mock.patch.object(removal_backup, 'path_change_signature', side_effect=edit_after_source_check):
            _, details = self.rejected(ValueError, 'changed (?:during|before)')
        self.assertNotIn('removal_backup_verified', details)

    def test_recovery_manifest_change_is_rejected(self):
        with self.after_backup(lambda _, backup: self.rewrite_preserving_timestamp(backup / 'removed-mod.json')):
            _, details = self.rejected(ValueError, 'manifest changed')
        self.assertNotIn('removal_backup_verified', details)

    def test_root_replacement_after_worker_is_rejected_with_identical_payload(self):
        def replace(root, _):
            retired = root.with_name('Retired fixture folder')
            root.rename(retired)
            root.mkdir()
            for item in retired.iterdir():
                (root / item.name).write_bytes(item.read_bytes())

        with self.after_backup(replace):
            _, details = self.rejected(ValueError, 'folder changed')
        self.assertNotIn('removal_backup_verified', details)

    def test_file_added_after_worker_is_rejected(self):
        with self.after_backup(lambda root, _: (root / 'extra.bin').write_bytes(b'late')):
            _, details = self.rejected(ValueError, 'folder changed')
        self.assertNotIn('removal_backup_verified', details)

    def test_copied_file_removed_after_worker_is_rejected(self):
        with self.after_backup(lambda _, backup: (backup / 'removed-mod/options.ini').unlink()):
            _, details = self.rejected(ValueError, 'folder changed')
        self.assertNotIn('removal_backup_verified', details)

    def test_disk_reserve_refuses_before_copy(self):
        with mock.patch.object(removal_backup.shutil, 'disk_usage', return_value=SimpleNamespace(free=0)):
            backup, details = self.rejected(ValueError, 'Not enough space')
        self.assertNotIn('removal_backup_verified', details)
        self.assertFalse((backup / 'removed-mod').exists())

    def test_disk_failure_during_copy_never_publishes_manifest(self):
        def fail(_source, destination, *_):
            destination.write_bytes(b'partial fixture')
            raise OSError(errno.ENOSPC, 'Fixture out of space')

        with mock.patch.object(removal_backup, '_copy_file', side_effect=fail):
            backup, details = self.rejected(OSError, 'out of space')
        self.assertFalse((backup / 'removed-mod.json').exists())
        self.assertNotIn('removal_backup_verified', details)

    def test_timeout_cancels_worker_and_never_enters_native_remove(self):
        started = Event()
        stopped = Event()

        def occupied(_root, _backup, _name, _context, cancelled):
            started.set()
            try:
                cancelled.wait(3)
                removal_backup._check_cancelled(cancelled)
            finally:
                stopped.set()

        def interrupted(_check, _timeout):
            self.assertTrue(started.wait(3))
            return False

        self.verifier._wait_until = interrupted
        with (mock.patch('mo2_codex_bridge.managed_operations.prepare_removal_backup', side_effect=occupied),
              mock.patch.object(archive_worker, '_MAX_WAIT_MS', 0)):
            backup, details = self.rejected(RuntimeError, 'verification timed out')
        self.assertTrue(stopped.wait(3))
        self.assertNotIn('removal_backup_verified', details)
        self.assertFalse((backup / 'removed-mod.json').exists())

    def test_linked_source_refuses_before_copy(self):
        os.link(self.folder / 'options.ini', self.root / 'fixture-link.ini')
        backup, details = self.rejected(ValueError, 'Linked or nonregular')
        self.assertNotIn('removal_backup_verified', details)
        self.assertFalse((backup / 'removed-mod').exists())

    def test_native_copy_flags_require_exclusive_destination_and_copy_links_as_links(self):
        if os.name != 'nt':
            return
        calls = []

        def copy(source, destination, progress, data, cancel, flags):
            calls.append(flags)
            return True

        with mock.patch.object(removal_backup, '_copy_api', return_value=(copy, lambda fn: fn)):
            removal_backup._copy_file(self.folder / 'options.ini', self.root / 'fake copy', None, None)
        self.assertEqual(calls, [0x801])

    def test_windows_non_ntfs_proof_has_an_exact_content_fallback(self):
        if os.name != 'nt':
            return
        with mock.patch.object(removal_backup, 'supports_archive_hash_reuse', return_value=False):
            result = self.remove()
        self.assertTrue(result['removal_backup_verified'])
        self.assertFalse(self.folder.exists())
        self.assertEqual((Path(result['mod_files_backup']) / 'options.ini').read_bytes(),
                         b'irreplaceable disposable bytes')

    def test_windows_non_ntfs_fallback_rejects_restored_mtime_edit(self):
        if os.name != 'nt':
            return
        with (mock.patch.object(removal_backup, 'supports_archive_hash_reuse', return_value=False),
              self.after_backup(lambda root, _: self.rewrite_preserving_timestamp(root / 'options.ini'))):
            _, details = self.rejected(ValueError, 'changed before native removal')
        self.assertNotIn('removal_backup_verified', details)

    def test_windows_non_ntfs_fallback_refuses_when_its_budget_is_exhausted(self):
        if os.name != 'nt':
            return
        with (mock.patch.object(removal_backup, 'supports_archive_hash_reuse', return_value=False),
              mock.patch.object(removal_backup, '_FALLBACK_CHECK_SECONDS', 0)):
            _, details = self.rejected(RuntimeError, 'filesystem verification time limit')
        self.assertNotIn('removal_backup_verified', details)
