"""Durable update checkpoints written by the normal bridge update path."""

from contextlib import nullcontext
from hashlib import sha256
import json
from unittest.mock import patch
from zipfile import ZipFile

from mo2_codex_bridge import managed_operations, staged_payload
from mo2_codex_bridge.archive_worker import ArchiveVerificationError
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.staged_recovery import STAGED_STATE_PROOF_VERSION, stage_state_digest
import test_operation_fixes as fixtures


JOB_ID = 'fixture-update'


class AbruptExit(BaseException):
    """Leave the durable job claim in place without a terminal receipt."""


class StagedUpdateCheckpointTests(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.make_plain_archive()

    def make_plain_archive(self, payload=b'value=new\n', *, fomod=False):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', payload)
            if fomod:
                archive.writestr('fomod/ModuleConfig.xml', '<config/>')

    def start_update(self, *, activate, approve_unverified=False):
        before = self.ops.snapshot()
        params = {'mod': 'B', 'name': 'Replacement', 'archive': str(self.archive),
                  'activate_update': activate, 'expected_profile': before['profile'],
                  'expected_revision': before['revision']}
        if approve_unverified:
            params.update(acknowledge_unverified_payload=True, expected_sha256=sha256(self.archive.read_bytes()).hexdigest())
        job = {'job_id': JOB_ID, 'action': 'update_archive', 'status': 'running', 'params': params}
        self.store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda path: self.store.link_backup(job, path)
        self.update_params = params
        try:
            result = self.ops.dispatch('update_archive', params)
        except Exception as error:
            job.update(status='failed', failure=error.bridge_failure)
            self.store.complete(job)
            raise
        job.update(status='done', result=result)
        self.store.complete(job)
        return result

    def checkpoint_path(self):
        backup, = (self.ops.data / 'backups').iterdir()
        return backup / 'staged-update.json'

    def checkpoint(self):
        return json.loads(self.checkpoint_path().read_bytes())

    def reopen_receipts(self):
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        return self.store[JOB_ID]

    def preview(self):
        return self.ops.dispatch('inspect_staged_update', {'job_id': JOB_ID})

    def test_intent_is_durable_before_install_and_stage_only_preview_is_read_only(self):
        native_install = self.organizer.installMod

        def verify_intent(archive, name):
            journal = self.checkpoint()
            self.assertEqual(journal['phase'], 'intent')
            self.assertEqual(journal['original']['name'], 'B')
            self.assertEqual(journal['replacement']['name'], name)
            self.assertFalse(journal['activate_update'])
            self.assertTrue(journal['original_identity'])
            return native_install(archive, name)

        with patch.object(self.organizer, 'installMod', side_effect=verify_intent):
            result = self.start_update(activate=False)
        self.assertTrue(result['installed'])
        self.assertFalse(result['update_activated'])
        journal = self.checkpoint()
        self.assertEqual(journal['phase'], 'verified')
        self.assertEqual(journal['proof']['file_count'], 1)
        before = self.ops.snapshot()
        self.assertEqual(journal['verified_revision'], before['revision'])
        self.assertEqual(journal['state_proof_version'], STAGED_STATE_PROOF_VERSION)
        self.assertEqual(journal['state_sha256'], stage_state_digest(before, protected_mods=('B', 'Replacement')))
        saved = self.checkpoint_path().read_bytes()
        self.reopen_receipts()
        with (patch.object(self.organizer, 'installMod') as install,
              patch.object(self.organizer.ml, 'setActive') as activate):
            observed = self.preview()
        install.assert_not_called()
        activate.assert_not_called()
        self.assertEqual(observed['status'], 'staged_only')
        self.assertTrue(observed['verified'])
        self.assertFalse(observed['eligible_for_resume_review'])
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(self.checkpoint_path().read_bytes(), saved)

    def test_crash_before_staged_evidence_requires_manual_review(self):
        def interrupt(_):
            raise AbruptExit()

        self.install_hook = interrupt
        with self.assertRaises(AbruptExit):
            self.start_update(activate=True)
        self.assertTrue((self.root / 'mods/Replacement/options.ini').exists())
        self.assertEqual(self.checkpoint()['phase'], 'intent')
        self.assertEqual(self.reopen_receipts()['status'], 'unknown')
        result = self.preview()
        self.assertEqual(result['status'], 'manual_review')
        self.assertFalse(result['verified'])

    def test_interruption_after_verified_stage_reopens_without_installing_again(self):
        with (patch.object(managed_operations, 'plan_activation', side_effect=AbruptExit),
              self.assertRaises(AbruptExit)):
            self.start_update(activate=True)
        self.assertEqual(self.checkpoint()['phase'], 'verified')
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.reopen_receipts()['status'], 'unknown')
        result = self.preview()
        self.assertEqual(result['status'], 'verified_stage')
        self.assertTrue(result['verified'])
        self.assertTrue(result['eligible_for_resume_review'])
        self.assertEqual(len(self.install_calls), 1)

    def test_activation_marker_precedes_the_first_priority_mutation(self):
        def interrupt(change, name, priority, *, recheck_payload):
            self.assertTrue(callable(recheck_payload))
            self.assertEqual(self.checkpoint()['phase'], 'activation_started')
            raise AbruptExit()

        with (patch.object(managed_operations, '_move', side_effect=interrupt),
              self.assertRaises(AbruptExit)):
            self.start_update(activate=True)
        self.assertEqual(self.reopen_receipts()['status'], 'unknown')
        result = self.preview()
        self.assertEqual(result['status'], 'manual_review')
        self.assertIn('activation_already_started', result['blockers'])

    def test_mismatched_staged_tree_never_produces_a_verified_checkpoint(self):
        self.make_plain_archive(payload=b'value=different\n')
        result = self.start_update(activate=False)
        self.assertTrue(result['installed'])
        self.assertEqual(self.checkpoint()['phase'], 'staged')
        self.assertNotIn('proof', self.checkpoint())
        self.assertEqual(result['warnings'], ['Staged files do not match the direct ZIP payload'])
        self.assertIn('staged_payload_not_verified', self.preview()['blockers'])
        self.assertEqual(self.preview()['warnings'], result['warnings'])

    def test_known_direct_zip_mismatch_refuses_activation(self):
        self.make_plain_archive(payload=b'value=bad\n')
        with (patch.object(managed_operations, '_move') as move,
              self.assertRaisesRegex(ValueError, 'Staged files do not match the direct ZIP payload') as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertTrue(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(refusal.exception.bridge_failure['recovery_details']['stage'], 'verify-staged-payload')
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'staged')
        self.assertNotIn('proof', self.checkpoint())
        self.assertEqual(self.checkpoint()['proof_reason'], 'Staged files do not match the direct ZIP payload')

    def assert_staged_refusal(self, error, reason):
        failure = error.bridge_failure
        self.assertEqual(failure['reason'], reason)
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual((self.root / 'mods/Replacement/options.ini').read_bytes(), b'value=new\n')
        journal = self.checkpoint()
        self.assertEqual(journal['phase'], 'staged')
        self.assertEqual(journal['proof_failure'], reason)
        self.assertEqual(journal['backup_id'], failure['backup_id'])
        self.assertNotIn('proof', journal)
        durable = self.reopen_receipts()
        self.assertEqual(durable['status'], 'failed')
        self.assertEqual(durable['failure']['backup_id'], journal['backup_id'])
        self.assertEqual(self.store.lookup(JOB_ID, 'update_archive', self.update_params), durable)
        review = self.preview()
        self.assertEqual(review['status'], 'manual_review')
        self.assertFalse(review['eligible_for_resume_review'])
        self.assertFalse(review['verified'])
        self.assertIn('staged_payload_not_verified', review['blockers'])
        self.assertEqual(len(self.install_calls), 1)

    def test_unreadable_payload_refuses_before_changing_priorities_or_activation(self):
        with (patch.object(staged_payload, '_staged_stream', side_effect=PermissionError('fixture unreadable')),
              patch.object(managed_operations, '_move') as move,
              patch.object(self.organizer.ml, 'setActive') as activate,
              self.assertRaises(PermissionError) as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        activate.assert_not_called()
        self.assert_staged_refusal(refusal.exception, 'staged_payload_read_failed')
        self.assertIn('could not be read', self.checkpoint()['proof_reason'])

    def assert_staged_worker_refusal(self, reason):
        run = self.ops.archive_verifier.run

        def fail_capture(task, *args, **kwargs):
            if getattr(task, 'func', task) is managed_operations.capture_staged_payload_with_evidence:
                raise ArchiveVerificationError(reason, 'fixture staged worker failure')
            return run(task, *args, **kwargs)

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=fail_capture),
              patch.object(managed_operations, '_move') as move,
              self.assertRaises(ArchiveVerificationError) as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assert_staged_refusal(refusal.exception, reason)

    def test_staged_worker_timeout_keeps_original_active(self):
        self.assert_staged_worker_refusal('archive_verification_timeout')

    def test_staged_worker_cancellation_keeps_original_active(self):
        self.assert_staged_worker_refusal('archive_verification_cancelled')

    def test_stage_only_read_error_reports_unverified_stage_without_reinstalling(self):
        with patch.object(staged_payload, '_staged_stream', side_effect=PermissionError('fixture unreadable')):
            result = self.start_update(activate=False)
        self.assertTrue(result['installed'])
        self.assertFalse(result['update_activated'])
        warning, = result['warnings']
        self.assertIn('could not be verified', warning)
        self.assertEqual(self.checkpoint()['proof_failure'], 'staged_payload_read_failed')
        self.assertNotIn('proof', self.checkpoint())
        self.reopen_receipts()
        self.assertEqual(self.preview()['warnings'], [warning])
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(len(self.install_calls), 1)

    def test_changed_plain_zip_layout_does_not_authorize_native_fallback(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Data/options.ini', b'value=new\n')
        with self.assertRaises(staged_payload.StagedPayloadMismatch) as refusal:
            self.start_update(activate=True)
        self.assert_staged_refusal(refusal.exception, 'staged_payload_mismatch')

    def test_malformed_zip_cannot_use_native_fallback_by_naming_a_fomod_entry(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('fomod/ModuleConfig.xml', '<config/>')
            archive.writestr('../unsafe.ini', 'x')
        with self.assertRaisesRegex(ValueError, 'Unsafe path') as refusal:
            self.start_update(activate=True)
        self.assert_staged_refusal(refusal.exception, 'staged_payload_verification_failed')

    def test_corrupt_fomod_payload_does_not_authorize_native_fallback(self):
        self.make_plain_archive(fomod=True)
        contents = self.archive.read_bytes()
        self.assertEqual(contents.count(b'value=new\n'), 1)
        self.archive.write_bytes(contents.replace(b'value=new\n', b'value=bad\n'))
        with self.assertRaisesRegex(ValueError, 'Could not verify the source ZIP payload') as refusal:
            self.start_update(activate=True)
        self.assert_staged_refusal(refusal.exception, 'staged_payload_verification_failed')

    def test_fomod_marker_does_not_override_a_worker_failure(self):
        self.make_plain_archive(fomod=True)
        self.assert_staged_worker_refusal('archive_verification_timeout')

    def test_valid_direct_zip_update_keeps_inactive_previous_mod_inactive(self):
        self.organizer.ml.setActive('B', False)
        result = self.start_update(activate=True)
        self.assertFalse(result['active'])
        self.assertFalse(result['previous_mod_active'])
        self.assertFalse(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertEqual(self.checkpoint()['proof']['file_count'], 1)

    def test_mismatch_refuses_priority_change_even_if_the_previous_mod_was_disabled(self):
        self.organizer.ml.setActive('B', False)
        self.make_plain_archive(payload=b'value=bad\n')
        with (patch.object(managed_operations, '_move') as move,
              self.assertRaises(staged_payload.StagedPayloadMismatch) as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertEqual(refusal.exception.bridge_failure['reason'], 'staged_payload_mismatch')
        self.assertFalse(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'staged')
        self.assertNotIn('proof', self.checkpoint())

    def test_explicit_non_zip_format_keeps_native_activation(self):
        target = self.archive.with_suffix('.7z')
        self.archive.rename(target)
        self.archive = target
        result = self.start_update(activate=True, approve_unverified=True)
        self.assertTrue(result['unverified_payload_acknowledged'])
        self.assertTrue(result['update_activated'])
        self.assertFalse(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertEqual(self.checkpoint()['proof_reason'], 'Automatic stage verification requires a simple ZIP')
        self.assertNotIn('proof', self.checkpoint())

    def test_unacknowledged_fomod_refusal_retains_original_job_and_cannot_resume(self):
        self.make_plain_archive(fomod=True)
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Replacement'})
        with self.assertRaises(ValueError) as refusal:
            self.start_update(activate=True)
        self.assert_staged_refusal(refusal.exception, 'unverified_payload_approval_required')

    def test_recognized_fomod_keeps_native_activation_without_claiming_payload_proof(self):
        self.make_plain_archive(fomod=True)
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Replacement'})
        result = self.start_update(activate=True, approve_unverified=True)
        self.assertTrue(result['unverified_payload_acknowledged'])
        self.assertTrue(result['update_activated'])
        self.assertFalse(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertEqual(result['warnings'], ['Native installer layout. Verify the installed files separately.'])
        self.assertEqual(self.checkpoint()['proof_reason'], 'A FOMOD layout needs manual review')
        self.assertNotIn('proof', self.checkpoint())
        self.assertNotIn('proof_failure', self.checkpoint())

    def test_write_revocation_during_payload_verification_stops_activation(self):
        revoked = False
        run = self.ops.archive_verifier.run

        def guarded_run(task, *args, **kwargs):
            nonlocal revoked
            result = run(task, *args, **kwargs)
            if getattr(task, "func", task) is managed_operations.capture_staged_payload_with_evidence:
                revoked = True
            return result

        def write_policy():
            if revoked:
                raise RuntimeError('Fixture revoked write permission')

        self.ops.write_policy_guard = write_policy
        with (patch.object(self.ops.archive_verifier, 'run', side_effect=guarded_run),
              patch.object(managed_operations, '_move') as move,
              self.assertRaisesRegex(RuntimeError, 'revoked write permission')):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'staged')

    def test_out_of_band_saved_list_edit_during_proof_stops_activation(self):
        run = self.ops.archive_verifier.run
        modlist = self.root / 'profile/modlist.txt'

        def guarded_run(task, *args, **kwargs):
            result = run(task, *args, **kwargs)
            if getattr(task, "func", task) is managed_operations.capture_staged_payload_with_evidence:
                modlist.write_bytes(modlist.read_bytes() + b'# disposable external edit\n')
            return result

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=guarded_run),
              patch.object(managed_operations, '_move') as move,
              self.assertRaisesRegex(RuntimeError, 'Saved profile files changed')):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertIn(b'disposable external edit', modlist.read_bytes())
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'staged')

    def test_fomod_outcome_remains_manual(self):
        self.make_plain_archive(fomod=True)
        result = self.start_update(activate=False)
        self.assertTrue(result['installed'])
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertNotIn('proof', self.checkpoint())
        self.assertFalse(self.preview()['verified'])
        self.assertNotIn('warnings', result)

    def test_wrapped_script_fomod_requires_review_before_activation(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Content/options.ini', b'value=new\n')
            archive.writestr('Content/FOMOD/Installer.CS', '// Native installer fixture')
        self.assert_unconfirmed_mapping()

    def assert_unconfirmed_mapping(self):
        with (patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as activate,
              self.assertRaisesRegex(ValueError, 'FOMOD') as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        activate.assert_not_called()
        self.assert_staged_refusal(refusal.exception, 'staged_payload_verification_failed')

    def test_nested_config_beside_direct_file_cannot_bypass_mismatch(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=bad\n')
            archive.writestr('reference/fomod/ModuleConfig.xml', '<config/>')
        self.assert_unconfirmed_mapping()

    def test_empty_sibling_also_blocks_sole_wrapper_even_with_dialog_evidence(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('other/', b'')
            archive.writestr('Content/options.ini', b'value=bad\n')
            archive.writestr('Content/fomod/ModuleConfig.xml', '<config/>')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Replacement'})
        self.assert_unconfirmed_mapping()

    def test_root_config_without_observed_fomod_acceptance_cannot_activate(self):
        self.make_plain_archive(fomod=True)
        self.assert_unconfirmed_mapping()

    def test_root_config_with_another_destination_cannot_activate(self):
        self.make_plain_archive(fomod=True)
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Other'})
        self.assert_unconfirmed_mapping()

    def test_wrapped_xml_with_parent_acceptance_preserves_native_activation(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Package/', b'')
            archive.writestr('Package/Content/options.ini', b'value=new\n')
            archive.writestr('Package/Content/FOMOD/ModuleConfig.xml', '<config/>')
        self.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': 'Replacement'})
        result = self.start_update(activate=True, approve_unverified=True)
        self.assertTrue(result['update_activated'])
        self.assertEqual(self.checkpoint()['proof_reason'], 'A FOMOD layout needs manual review')
        self.assertNotIn('proof', self.checkpoint())

    def exchange_folder(self, name):
        path = self.root / 'mods' / name
        previous = path.with_name(name + '.aside')
        path.rename(previous)
        path.mkdir()
        self.assertNotEqual(path.stat().st_ino, previous.stat().st_ino)

    def assert_original_swapped_during_hashing(self, *, activate):
        run = self.ops.archive_verifier.run

        def exchange_on_delivery(task, *args, **kwargs):
            result = run(task, *args, **kwargs)
            if getattr(task, 'func', task) is managed_operations.capture_staged_payload_with_evidence:
                self.exchange_folder('B')
            return result

        active = self.ops.is_active('B')
        with (patch.object(self.ops.archive_verifier, 'run', side_effect=exchange_on_delivery),
              patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as enable,
              self.assertRaisesRegex(ValueError, 'original mod folder identity')):
            self.start_update(activate=activate)
        move.assert_not_called()
        enable.assert_not_called()
        self.assertEqual(self.ops.is_active('B'), active)
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertIn(('+B' if active else '-B'), (self.root / 'profile/modlist.txt').read_text().splitlines())
        self.assertEqual(self.reopen_receipts()['status'], 'failed')
        self.assertFalse(self.preview()['verified'])

    def test_original_exchange_after_worker_blocks_transfer(self):
        self.assert_original_swapped_during_hashing(activate=True)

    def test_disabled_original_exchange_after_worker_blocks_move(self):
        self.organizer.ml.setActive('B', False)
        self.assert_original_swapped_during_hashing(activate=True)

    def test_stage_only_original_exchange_cannot_report_preservation(self):
        self.assert_original_swapped_during_hashing(activate=False)

    def test_replacement_exchange_before_worker_cannot_adopt_an_identical_tree(self):
        run = self.ops.archive_verifier.run

        def exchange_then_hash(task, *args, **kwargs):
            if getattr(task, 'func', task) is managed_operations.capture_staged_payload_with_evidence:
                self.exchange_folder('Replacement')
                (self.root / 'mods/Replacement/options.ini').write_bytes(b'value=new\n')
            return run(task, *args, **kwargs)

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=exchange_then_hash),
              patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              self.assertRaisesRegex(ValueError, 'staged mod folder identity')):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.reopen_receipts()['status'], 'failed')

    def test_non_zip_stage_exchange_during_priority_stops_activation(self):
        self.archive = self.archive.rename(self.archive.with_suffix('.7z'))
        move = self.organizer.ml.setPriority

        def move_then_exchange(name, priority):
            moved = move(name, priority)
            self.exchange_folder('Replacement')
            return moved

        with (patch.object(self.organizer.ml, 'setPriority', side_effect=move_then_exchange),
              patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as enable,
              self.assertRaisesRegex(ValueError, 'staged mod folder identity')):
            self.start_update(activate=True, approve_unverified=True)
        enable.assert_not_called()
        self.assertEqual(self.reopen_receipts()['status'], 'failed')

    def test_original_exchange_in_last_activation_policy_check_keeps_both_enabled(self):
        step = managed_operations._Change.step
        active = self.organizer.ml.setActive

        def intercept(change, stage, **kwargs):
            if stage == 'disable-previous-version':
                with patch.object(self.ops, 'check_write_policy', side_effect=lambda: self.exchange_folder('B')):
                    return step(change, stage, **kwargs)
            return step(change, stage, **kwargs)

        with (patch.object(managed_operations._Change, 'step', intercept),
              patch.object(self.organizer.ml, 'setActive', wraps=active) as activate,
              self.assertRaisesRegex(ValueError, 'original mod folder identity')):
            self.start_update(activate=True)
        activate.assert_called_once_with('Replacement', True)
        self.assertTrue(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertEqual(self.reopen_receipts()['status'], 'failed')

    def test_original_exchange_at_final_payload_recheck_cannot_report_preservation(self):
        step = managed_operations._Change.step

        def intercept(change, stage, **kwargs):
            if stage == 'recheck-activated-stage-payload':
                self.exchange_folder('B')
            return step(change, stage, **kwargs)

        with (patch.object(managed_operations._Change, 'step', intercept),
              self.assertRaisesRegex(ValueError, 'original mod folder identity')):
            self.start_update(activate=True)
        failure = self.reopen_receipts()['failure']
        self.assertEqual(self.checkpoint()['phase'], 'activation_started')
        self.assertFalse(failure['recovery_details']['observed_activation']['original']['active'])
        self.assertTrue(failure['recovery_details']['observed_activation']['replacement']['active'])

    def test_transformed_and_special_names_refused_before_hashing_on_both_routes(self):
        for action in ('install_archive', 'update_archive'):
            extra = {'mod': 'B'} if action == 'update_archive' else {}
            for name in ('Two  Spaces', 'Non\xa0Breaking', 'New_separator', 'ModBackup23', 'Newbackup',
                         'New_SEPARATOR', 'CONIN$', 'LPT².log', 'CON .txt', 'OtherBackup0', 'b'):
                with self.subTest(action=action, name=name):
                    with (patch.object(managed_operations, '_archive_hash', side_effect=AssertionError('hashed')),
                          self.assertRaises(ValueError)):
                        self.change(action, archive=str(self.archive), name=name, **extra)
        self.assertEqual(self.install_calls, [])

    def test_native_special_mod_is_refused_before_activation(self):
        def mark_backup(name):
            self.organizer.ml.getMod(name).isBackup = lambda: True

        self.install_hook = mark_backup
        with (patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as activate,
              self.assertRaisesRegex(RuntimeError, 'regular mod')):
            self.install_change(active=False)
        activate.assert_not_called()
        self.assertFalse(self.ops.is_active('New version'))

    def test_fomod_directory_without_config_does_not_authorize_native_fallback(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=new\n')
            archive.writestr('fomod/info.xml', '<info/>')
            archive.writestr('fomod/ModuleConfig.xml', b'')
        with self.assertRaisesRegex(ValueError, 'without a recognized installer configuration') as refusal:
            self.start_update(activate=True)
        self.assert_staged_refusal(refusal.exception, 'staged_payload_verification_failed')

    def test_completed_activation_does_not_report_a_recoverable_stage(self):
        result = self.start_update(activate=True)
        self.assertTrue(result['update_activated'])
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertFalse(self.ops.is_active('B'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertEqual(self.preview()['status'], 'completed')
