"""Preserve the previous version when proven staged contents drift."""

import os
from unittest import skipUnless
from unittest.mock import patch
from zipfile import ZipFile

from mo2_codex_bridge import managed_operations, staged_payload
from mo2_codex_bridge.archive_worker import archive_identity
from mo2_codex_bridge.job_store import JobStore
import test_operation_fixes as fixtures
import test_staged_update_checkpoint as checkpoints


class StagedActivationEvidenceTests(fixtures.OperationFixture):
    make_plain_archive = checkpoints.StagedUpdateCheckpointTests.make_plain_archive
    start_update = checkpoints.StagedUpdateCheckpointTests.start_update
    checkpoint_path = checkpoints.StagedUpdateCheckpointTests.checkpoint_path
    checkpoint = checkpoints.StagedUpdateCheckpointTests.checkpoint

    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.make_plain_archive()
        self.stage_payload = self.root / 'mods/Replacement/options.ini'

    def change_staged_bytes(self, path=None):
        path = self.stage_payload if path is None else path
        before = path.stat()
        path.write_bytes(b'value=bad\n')
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))

    def assert_stage_refused(self, refusal, step, *, replacement_active=False):
        failure = refusal.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])  # Installation already happened.
        self.assertEqual(failure['recovery_details']['stage'], step)
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(self.ops.is_active('Replacement'), replacement_active)
        self.assertEqual(self.stage_payload.read_bytes(), b'value=bad\n')

    def test_worker_result_matches_file_at_delivery(self):
        run = self.ops.archive_verifier.run

        def verify_then_edit(task, *args, **kwargs):
            value = run(task, *args, **kwargs)
            if task is managed_operations.capture_staged_payload_with_evidence:
                proof, _ = value
                self.assertEqual(proof['file_count'], 1)
                self.change_staged_bytes()
            return value

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=verify_then_edit),
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.start_update(activate=True)
        self.assert_stage_refused(refusal, 'recheck-staged-payload-after-verification')
        self.assertEqual(self.checkpoint()['phase'], 'staged')
        self.assertNotIn('proof', self.checkpoint())

    def test_plan_cannot_enable_a_changed_replacement(self):
        plan = managed_operations._plan_update_activation

        def plan_then_edit(*args):
            outcome = plan(*args)
            self.change_staged_bytes()
            return outcome

        with (patch.object(managed_operations, '_plan_update_activation', side_effect=plan_then_edit),
              patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move,
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assert_stage_refused(refusal, 'recheck-staged-payload-before-activation')

    def test_priority_change_does_not_authorize_enable_after_file_drift(self):
        move = self.organizer.ml.setPriority

        def move_then_edit(name, priority):
            result = move(name, priority)
            if name == 'Replacement':
                self.change_staged_bytes()
            return result

        with (patch.object(self.organizer.ml, 'setPriority', side_effect=move_then_edit),
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.start_update(activate=True)
        self.assert_stage_refused(refusal, 'recheck-staged-payload-before-enabling-replacement')

    def test_native_enable_callback_edit_leaves_original_active(self):
        set_active = self.organizer.ml.setActive

        def enable_then_edit(name, active):
            result = set_active(name, active)
            if name == 'Replacement' and active:
                self.change_staged_bytes()
            return result

        with (patch.object(self.organizer.ml, 'setActive', side_effect=enable_then_edit),
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.start_update(activate=True)
        self.assert_stage_refused(refusal, 'recheck-staged-payload-before-disabling-original', replacement_active=True)
        details = refusal.exception.bridge_failure['recovery_details']
        self.assertEqual(details['observed_activation'], {
            'original': {'name': 'B', 'active': True},
            'replacement': {'name': 'Replacement', 'active': True},
        })
        self.assertIn('native activation', details['rollback_skipped_reason'])

    def test_valid_fomod_update_keeps_native_activation_behavior(self):
        self.make_plain_archive(fomod=True)
        result = self.start_update(activate=True)
        self.assertTrue(result['update_activated'])
        self.assertFalse(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertEqual(self.checkpoint()['phase'], 'completed')
        self.assertIn('FOMOD', self.checkpoint()['proof_reason'])
        self.assertNotIn('proof', self.checkpoint())

    def test_native_data_directory_mapping_reports_unproven_layout(self):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('Wrapper/Data/options.ini', b'value=new\n')
        result = self.start_update(activate=True)
        self.assertTrue(result['update_activated'])
        self.assertFalse(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertEqual(self.stage_payload.read_bytes(), b'value=new\n')
        self.assertEqual(result['warnings'], ['Staged files do not match the direct ZIP payload'])
        self.assertNotIn('proof', self.checkpoint())

    @skipUnless(os.name == 'nt', 'requires Windows subtree notifications')
    def test_change_in_already_checked_file_leaves_original_active(self):
        with ZipFile(self.archive, 'w') as archive:
            for name in ('options.ini', 'other.ini'):
                archive.writestr(name, b'value=new\n')
        stage = self.stage_payload.parent
        self.install_hook = lambda name: (stage / 'other.ini').write_bytes(b'value=new\n')
        read_signature = staged_payload.path_change_signature
        sampled = []

        def verify_then_edit(path, *, deny_writers):
            signature = read_signature(path, deny_writers=deny_writers)
            if self.ops.is_active('Replacement') and self.ops.is_active('B'):
                sampled.append(path)
                if len(sampled) == 2:
                    self.change_staged_bytes(sampled[0])
            return signature

        with (patch.object(staged_payload, 'path_change_signature', side_effect=verify_then_edit),
              self.assertRaisesRegex(staged_payload.StagedPayloadEvidenceChanged,
                                     'changed during final evidence verification') as refusal):
            self.start_update(activate=True)
        self.assertEqual(set(sampled), {stage / 'options.ini', stage / 'other.ini'})
        self.assertEqual(sampled[0].read_bytes(), b'value=bad\n')
        recovery = refusal.exception.bridge_failure['recovery_details']
        self.assertEqual(recovery['stage'], 'recheck-staged-payload-before-disabling-original')
        self.assertTrue(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))

    @skipUnless(os.name == 'nt', 'requires Windows subtree notifications')
    def test_monitor_failure_during_worker_does_not_authorize_unproven_activation(self):
        with (patch.object(staged_payload, '_TreeWatch', side_effect=OSError('Fixture monitor unavailable')),
              patch.object(managed_operations, '_move') as move,
              self.assertRaisesRegex(staged_payload.StagedPayloadEvidenceChanged,
                                     'Could not monitor the staged payload') as refusal):
            self.start_update(activate=True)
        move.assert_not_called()
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(refusal.exception.bridge_failure['recovery_details']['stage'], 'verify-staged-payload')
        self.assertEqual(self.checkpoint()['phase'], 'staged')
        self.assertNotIn('proof', self.checkpoint())

    @skipUnless(os.name == 'nt', 'requires Windows subtree notifications')
    def test_monitor_remains_open_through_final_authorization_callback(self):
        stage = self.root / 'verified-stage'
        stage.mkdir()
        payload = stage / 'options.ini'
        payload.write_bytes(b'value=new\n')
        _, evidence = staged_payload.capture_staged_payload_with_evidence(
            self.archive, archive_identity(self.archive), stage)
        with self.assertRaisesRegex(staged_payload.StagedPayloadEvidenceChanged,
                                    'changed during final evidence verification'):
            staged_payload.confirm_staged_payload_current(
                stage, evidence, before_watch_sample=lambda: self.change_staged_bytes(payload))
