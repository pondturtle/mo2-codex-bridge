"""Fresh installs and pre-recovery name checks on disposable archive fixtures."""

from contextlib import contextmanager, nullcontext
import hashlib
import json
import os
from threading import get_ident
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

from mo2_codex_bridge import managed_operations as managed, operations, staged_payload
from mo2_codex_bridge.job_store import JobStore
from test_archive_worker import ArchiveWorkerFixture
from test_operation_fixes import OperationFixture


class ArchiveReceipts(OperationFixture):
    def receipt(self, action, name, **options):
        state = self.ops.snapshot()
        params = dict(name=name, archive=str(self.archive), expected_revision=state['revision'],
                      expected_profile=state['profile'], **options)
        store = JobStore(self.ops.data)
        job = dict(job_id='archive-' + action, action=action, params=params, status='running')
        store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda path: store.link_backup(job, path)
        try:
            result = self.ops.dispatch(action, params)
        except (ValueError, RuntimeError, OSError) as error:
            job.update(status='failed', failure=error.bridge_failure)
        else:
            job.update(status='done', result=result)
        store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        return JobStore(self.ops.data).lookup(job['job_id'], action, params)

    def test_bad_name_on_either_route_leaves_only_the_job_receipt(self):
        for action, options in [('install_archive', {}), ('update_archive', {'mod': 'B'})]:
            with self.subTest(action=action):
                job = self.receipt(action, 'Two  spaces', **options)
                self.assertEqual(job['status'], 'failed')
                self.assertFalse(job['failure']['changes_may_have_occurred'])
                self.assertEqual(job['failure']['phase'], 'preflight')
                self.assertNotIn('backup_id', job['failure'])
                self.assertNotIn('backup_id', job)
        self.assertFalse((self.ops.data / 'backups').exists())
        self.assertEqual(self.install_calls, [])

    def test_rejects_reserved_occupied_and_non_string_names_without_backup_or_hash(self):
        (self.root / 'mods/On disk').mkdir()
        inventory = self.organizer.ml.allMods() + ['Not in profile']
        with (patch.object(self.organizer.ml, 'allMods', return_value=inventory),
              patch.object(operations, 'snapshot_for_backup', wraps=operations.snapshot_for_backup) as backup,
              patch.object(managed, '_archive_hash', wraps=managed._archive_hash) as archive_hash):
            for action, options in [('install_archive', {}), ('update_archive', {'mod': 'B'})]:
                for name in ('Non\xa0breaking', 'A_separator', 'ModBackup1', 'CONIN$', 'Overwrite',
                             'b', 'On disk', 'NOT IN PROFILE', None, False, [], {}):
                    with self.subTest(action=action, name=name):
                        with self.assertRaises(ValueError) as caught:
                            self.change(action, name=name, archive=str(self.archive), **options)
                        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            backup.assert_not_called()
            archive_hash.assert_not_called()
        self.assertFalse((self.ops.data / 'backups').exists())
        self.assertEqual(self.install_calls, [])

    def test_destination_created_at_handoff_stops_both_operations(self):
        for action, options in [('install_archive', {}), ('update_archive', {'mod': 'B'})]:
            name = 'Target ' + action
            path = self.root / 'mods' / name

            @contextmanager
            def installer():
                path.mkdir()
                yield

            self.ops.archive_installer = installer
            job = self.receipt(action, name, **options)
            self.assertEqual(job['status'], 'failed')
            self.assertFalse(job['failure']['changes_may_have_occurred'])
            self.assertIn('already exists', job['failure']['message'])
            self.assertTrue((self.ops.data / 'backups' / job['failure']['backup_id'] / 'error.json').is_file())
            self.assertEqual(list(path.iterdir()), [])
        self.assertEqual(self.install_calls, [])

    def test_verified_fresh_install_checks_native_inventory_twice(self):
        ml = self.organizer.ml
        with patch.object(ml, 'allMods', wraps=ml.allMods) as names:
            result = self.install_change(active=True)
        self.assertEqual(names.call_count, 2)
        self.assertIs(result.get('payload_verified'), True)

    def test_wrong_bytes_with_unchanged_approved_source_are_a_durable_partial_failure(self):
        digest = hashlib.sha256(self.archive.read_bytes()).hexdigest()
        path = self.root / 'mods/Fresh/options.ini'
        self.install_hook = lambda name: path.write_bytes(b'value=bad\n')
        ml = self.organizer.ml
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as enable,
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as move):
            job = self.receipt('install_archive', 'Fresh', active=True, priority=0, expected_sha256=digest)
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(len(self.install_calls), 1)
        move.assert_not_called()
        enable.assert_not_called()
        failure = job['failure']
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(failure['reason'], 'staged_payload_mismatch')
        self.assertFalse(failure['recovery_details']['staged_mod']['active_when_staged'])
        self.assertFalse(self.ops.is_active('Fresh'))
        self.assertEqual(path.read_bytes(), b'value=bad\n')
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((backup / 'error.json').read_bytes())['reason'], failure['reason'])
        self.assertFalse((backup / 'result.json').exists())
        self.assertFalse((backup / 'staged-update.json').exists())

    def test_disabled_mismatch_is_preserved_with_explicit_warning(self):
        self.install_hook = lambda name: (self.root / 'mods' / name / 'extra').write_bytes(b'extra')
        job = self.receipt('install_archive', 'Fresh', active=False)
        self.assertEqual(job['status'], 'done')
        result = job['result']
        self.assertTrue(result['installed'])
        self.assertFalse(result['active'])
        self.assertIs(result.get('payload_verified'), False)
        self.assertIn('do not match', result['warnings'][0])


class FreshPayloadTests(ArchiveWorkerFixture):
    def setUp(self):
        super().setUp()
        self.folder = self.root / 'mods/New version'
        self.payload = self.folder / 'options.ini'
        self.enable = self.enterContext(patch.object(self.organizer.ml, 'setActive',
                                                     wraps=self.organizer.ml.setActive))

    def change_file(self):
        before = self.payload.stat()
        self.payload.write_bytes(b'value=bad\n')
        os.utime(self.payload, ns=(before.st_atime_ns, before.st_mtime_ns))

    def test_direct_zip_matches_on_worker_and_does_not_count_generated_metadata(self):
        with ZipFile(self.archive, 'w', compression=ZIP_DEFLATED) as archive:
            archive.writestr('options.ini', b'value=new\n')
            archive.writestr('textures/sample.dds', b'sample')

        def finish(name):
            (self.folder / 'textures').mkdir()
            (self.folder / 'textures/sample.dds').write_bytes(b'sample')
            (self.folder / 'meta.ini').write_bytes(b'[General]\n')

        self.install_hook = finish
        read = staged_payload._read_digest
        readers = []

        def record(stream, *args):
            readers.append(get_ident())
            return read(stream, *args)

        with patch.object(staged_payload, '_read_digest', side_effect=record):
            result = self.install_change(active=True, priority=0)
        self.assertTrue(result['active'])
        self.assertIs(result.get('payload_verified'), True)
        self.assertEqual((result['payload_files'], result['payload_bytes']), (2, 16))
        self.assertTrue(readers)
        self.assertNotIn(get_ident(), readers)
        self.assertNotIn('warnings', result)
        self.enable.assert_called_once_with('New version', True)

    def test_folder_swap_before_worker_cannot_adopt_identical_tree(self):
        run = self.ops.archive_verifier.run

        def swap(task, *args, **kwargs):
            if getattr(task, 'func', task) is managed.capture_staged_payload_with_evidence:
                self.folder.rename(self.folder.with_name('aside'))
                self.folder.mkdir()
                self.payload.write_bytes(b'value=new\n')
            return run(task, *args, **kwargs)

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=swap),
              patch.object(staged_payload, '_list_staged') as walked,
              self.assertRaisesRegex(ValueError, 'folder identity')):
            self.install_change(active=True)
        self.enable.assert_not_called()
        walked.assert_not_called()

    def test_change_during_priority_prevents_enable_even_with_restored_timestamps(self):
        move = self.organizer.ml.setPriority

        def move_and_change(name, priority):
            moved = move(name, priority)
            self.change_file()
            return moved

        with (patch.object(self.organizer.ml, 'setPriority', side_effect=move_and_change),
              self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
            self.install_change(active=True, priority=0)
        self.enable.assert_not_called()
        self.assertFalse(self.ops.is_active('New version'))

    def test_namespace_change_after_final_policy_prevents_enable(self):
        step = managed._Change.step

        def inject(change, stage, **kwargs):
            step(change, stage, **kwargs)
            if stage == 'set-new-mod-active':
                (self.folder / 'late.txt').write_bytes(b'late')

        with (patch.object(managed._Change, 'step', inject),
              self.assertRaises(staged_payload.StagedPayloadEvidenceChanged)):
            self.install_change(active=True)
        self.enable.assert_not_called()

    def test_post_save_drift_invalidates_success_and_reports_native_state(self):
        save = self.organizer.pl.write_files

        def save_and_change():
            save()
            self.change_file()

        with (patch.object(self.organizer.pl, 'write_files', side_effect=save_and_change),
              self.assertRaises(staged_payload.StagedPayloadEvidenceChanged) as caught):
            self.install_change(active=True)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue(failure['recovery_details']['observed_activation']['installed']['active'])
        self.assertFalse((self.ops.data / 'backups' / failure['backup_id'] / 'result.json').exists())

    def test_unreachable_marker_cannot_mask_an_altered_payload(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=bad\n')
            archive.writestr('Docs/FOMOD/ModuleConfig.xml', '<config/>')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'New version'})
        with self.assertRaisesRegex(ValueError, 'FOMOD'):
            self.install_change(active=True)
        self.enable.assert_not_called()

    def test_fomod_requires_approval_bound_to_this_destination(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('FOMOD/ModuleConfig.xml', '<config/>')
            archive.writestr('Source/options.ini', b'value=new\n')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Different'})
        with self.assertRaisesRegex(ValueError, 'FOMOD acceptance'):
            self.install_change(active=True)
        self.enable.assert_not_called()

    def test_accepted_wrapped_fomod_uses_native_mapping_and_warns(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Package/FOMOD/ModuleConfig.xml', '<config/>')
            archive.writestr('Package/Source/options.ini', b'value=new\n')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'New version'})
        self.assert_native_result(self.approve_native_install())

    def test_non_zip_remains_native_and_warns(self):
        self.archive = self.archive.rename(self.archive.with_suffix('.7z'))
        self.assert_native_result(self.approve_native_install())

    def approve_native_install(self):
        return self.install_change(active=True, acknowledge_unverified_payload=True,
                                   expected_sha256=hashlib.sha256(self.archive.read_bytes()).hexdigest())

    def assert_native_result(self, result):
        self.assertTrue(result['active'])
        self.assertTrue(result['unverified_payload_acknowledged'])
        self.assertIs(result.get('payload_verified'), False)
        self.assertNotIn('payload_files', result)
        self.assertIn('Native installer layout', result['warnings'][0])
        self.enable.assert_called_once_with('New version', True)
