"""Durable update checkpoints written by the normal bridge update path."""

import json
from unittest.mock import patch
from zipfile import ZipFile

from mo2_codex_bridge import managed_operations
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

    def start_update(self, *, activate):
        before = self.ops.snapshot()
        params = {'mod': 'B', 'name': 'Replacement', 'archive': str(self.archive),
                  'activate_update': activate, 'expected_profile': before['profile'],
                  'expected_revision': before['revision']}
        job = {'job_id': JOB_ID, 'action': 'update_archive', 'status': 'running', 'params': params}
        self.store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda path: self.store.link_backup(job, path)
        result = self.ops.dispatch('update_archive', params)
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
        def interrupt(change, name, priority):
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

    def test_write_revocation_during_payload_verification_stops_activation(self):
        revoked = False
        run = self.ops.archive_verifier.run

        def guarded_run(task, *args, **kwargs):
            nonlocal revoked
            result = run(task, *args, **kwargs)
            if task is managed_operations.capture_staged_payload_with_evidence:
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
            if task is managed_operations.capture_staged_payload_with_evidence:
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

    def test_completed_activation_does_not_report_a_recoverable_stage(self):
        result = self.start_update(activate=True)
        self.assertTrue(result['update_activated'])
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertFalse(self.ops.is_active('B'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertEqual(self.preview()['status'], 'completed')
