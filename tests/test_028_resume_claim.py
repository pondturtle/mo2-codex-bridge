"""Renew only an exact staged resume approval proven to have expired before native activation."""

from concurrent.futures import ThreadPoolExecutor
import json
from threading import Barrier
from unittest.mock import patch

from mo2_codex_bridge import staged_resume
from mo2_codex_bridge.common import digest, legacy_snapshot_revision, write_json
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.staged_recovery import (
    RESUME_CLAIM, RESUME_EXPIRED_PHASE, RESUME_EXPIRED_REASON, RESUME_JOURNAL, _resume_claim_state,
    stage_state_digest,
)
import test_operation_fixes as fixtures
import test_staged_update_checkpoint as checkpoints
import test_staged_update_resume as baseline


class StagedResumeExpiryTests(fixtures.OperationFixture):
    make_plain_archive = baseline.StagedResumeTests.make_plain_archive
    interrupted_stage = baseline.StagedResumeTests.interrupted_stage
    restart_receipts = baseline.StagedResumeTests.restart_receipts
    preview = baseline.StagedResumeTests.preview
    request = baseline.StagedResumeTests.request
    assert_no_activation = baseline.StagedResumeTests.assert_no_activation

    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.make_plain_archive()

    def expire_claim(self, preview, *, request_id='resume-expired'):
        deadline = int(preview['resume_token'].split('.')[1])
        before = self.ops.snapshot()
        claim_started = False
        claim_stage = staged_resume._claim_stage

        def claim_then_expire(*args):
            nonlocal claim_started
            result = claim_stage(*args)
            claim_started = True
            return result

        saved = self.root / 'profile'
        saved_bytes = {path.name: path.read_bytes() for path in saved.iterdir()}
        with (patch.object(staged_resume, 'monotonic_ns', side_effect=lambda: deadline if claim_started else deadline - 1),
              patch.object(staged_resume, '_claim_stage', side_effect=claim_then_expire),
              patch.object(self.organizer.ml, 'setActive') as active,
              patch.object(self.organizer.ml, 'setPriority') as priority,
              self.assertRaisesRegex(ValueError, 'approval expired') as refusal):
            self.request(preview, request_id=request_id)
        self.assertTrue(claim_started)
        active.assert_not_called()
        priority.assert_not_called()
        self.assertEqual({path.name: path.read_bytes() for path in saved.iterdir()}, saved_bytes)
        self.assert_no_activation(before)
        failure = refusal.exception.bridge_failure
        self.assertEqual(failure['reason'], RESUME_EXPIRED_REASON)
        self.assertFalse(failure['changes_may_have_occurred'])
        folder = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((folder / RESUME_JOURNAL).read_bytes())['phase'], RESUME_EXPIRED_PHASE)
        return folder

    def test_expiry_after_durable_claim_can_be_approved_again_after_restart(self):
        preview = self.interrupted_stage()
        expired_backup = self.expire_claim(preview)
        old_claim = (self.original_backup / RESUME_CLAIM).read_bytes()
        expired_journal = (expired_backup / RESUME_JOURNAL).read_bytes()
        self.restart_receipts()
        self.ops.resume_token_key = b'fresh bridge session after restart'.ljust(32, b'!')
        fresh = self.preview()
        self.assertEqual(fresh['status'], 'verified_stage')
        self.assertNotEqual(fresh['resume_token'], preview['resume_token'])
        self.assertEqual(fresh['expected_revision'], preview['expected_revision'])

        result = self.request(fresh, request_id='resume-fresh')
        self.assertTrue(result['update_activated'])
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertFalse(self.ops.is_active('B'))
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual((self.original_backup / RESUME_CLAIM).read_bytes(), old_claim)
        self.assertEqual((expired_backup / RESUME_JOURNAL).read_bytes(), expired_journal)
        renewed = json.loads((expired_backup / RESUME_CLAIM).read_bytes())
        self.assertEqual(renewed['resume_job_id'], 'resume-fresh')
        self.restart_receipts()
        completed = self.preview()
        self.assertEqual(completed['status'], 'completed')
        self.assertEqual(completed['resume_job_id'], 'resume-fresh')
        self.assertNotIn('resume_token', completed)

    def test_old_still_valid_approval_does_not_authorize_renewed_claim_slot(self):
        preview = self.interrupted_stage()
        with patch.object(staged_resume, 'monotonic_ns', return_value=10_000_000_000_000):
            another = self.preview()
        expired_backup = self.expire_claim(preview)
        with (patch.object(staged_resume, 'monotonic_ns', return_value=10_000_000_000_001),
              self.assertRaisesRegex(ValueError, 'does not match')):
            self.request(another, request_id='resume-old-slot')
        self.assertFalse((expired_backup / RESUME_CLAIM).exists())

    def test_multiple_expiries_keep_all_prior_claims_and_each_requires_fresh_approval(self):
        first = self.expire_claim(self.interrupted_stage(), request_id='resume-expired-first')
        self.restart_receipts()
        second = self.expire_claim(self.preview(), request_id='resume-expired-second')
        self.restart_receipts()
        result = self.request(self.preview(), request_id='resume-fresh')
        self.assertTrue(result['update_activated'])
        for folder, job_id in ((self.original_backup, 'resume-expired-first'),
                               (first, 'resume-expired-second'), (second, 'resume-fresh')):
            self.assertEqual(json.loads((folder / RESUME_CLAIM).read_bytes())['resume_job_id'], job_id)
        self.restart_receipts()
        self.assertEqual(self.preview()['resume_job_id'], 'resume-fresh')

    def test_expiry_during_final_payload_recheck_is_still_before_activation(self):
        preview = self.interrupted_stage()
        deadline = int(preview['resume_token'].split('.')[1])
        before = self.ops.snapshot()
        expires = False
        apply = staged_resume._apply_update_activation

        def simulate_payload_recheck(*args, recheck_payload):
            def recheck_after_delay(*, held):
                nonlocal expires
                expires = True
                self.assertIsNotNone(held)
                recheck_payload(held=held)

            return apply(*args, recheck_payload=recheck_after_delay)

        with (patch.object(staged_resume, 'monotonic_ns', side_effect=lambda: deadline if expires else deadline - 1),
              patch.object(staged_resume, '_apply_update_activation', side_effect=simulate_payload_recheck),
              self.assertRaisesRegex(ValueError, 'approval expired') as refusal):
            self.request(preview)
        self.assertTrue(expires)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_activation(before)
        self.restart_receipts()
        self.assertIn('resume_token', self.preview())

    def test_successor_has_one_exclusive_writer(self):
        preview = self.interrupted_stage()
        expired_backup = self.expire_claim(preview)
        original = (self.original_backup / RESUME_CLAIM).read_bytes()
        outcome, slot = _resume_claim_state(self.ops, self.original_backup, checkpoints.JOB_ID)
        self.assertIsNone(outcome)
        self.assertEqual(slot.backup, expired_backup)
        barrier = Barrier(2)

        def reserve(job_id):
            barrier.wait(timeout=5)
            try:
                recheck = staged_resume._claim_stage(slot, {'resume_job_id': job_id})
            except ValueError:
                return None
            recheck()
            return job_id

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(reserve, ('first-successor', 'second-successor')))
        winner, = [item for item in results if item is not None]
        self.assertEqual(json.loads((expired_backup / RESUME_CLAIM).read_bytes())['resume_job_id'], winner)
        self.assertEqual((self.original_backup / RESUME_CLAIM).read_bytes(), original)

    def test_predecessor_bytes_changed_during_planning_prevent_successor_claim(self):
        first = self.expire_claim(self.interrupted_stage())
        preview = self.preview()
        before = self.ops.snapshot()
        original_plan = staged_resume._plan_update_activation
        link = first / 'job.json'

        def plan_then_edit_predecessor(*args):
            result = original_plan(*args)
            link.write_bytes(link.read_bytes() + b'\n')
            return result

        with (patch.object(staged_resume, '_plan_update_activation', side_effect=plan_then_edit_predecessor),
              patch.object(self.organizer.ml, 'setActive') as active,
              patch.object(self.organizer.ml, 'setPriority') as priority,
              self.assertRaisesRegex(ValueError, 'claim or ancestry changed') as refusal):
            self.request(preview, request_id='resume-after-predecessor-edit')
        active.assert_not_called()
        priority.assert_not_called()
        self.assertFalse((first / RESUME_CLAIM).exists())
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_activation(before)

    def test_predecessor_bytes_changed_after_successor_claim_prevent_native_setters(self):
        first = self.expire_claim(self.interrupted_stage())
        preview = self.preview()
        before = self.ops.snapshot()
        original_write = staged_resume.write_json
        predecessor_journal = first / RESUME_JOURNAL

        def write_then_edit_predecessor(path, record):
            original_write(path, record)
            if record['phase'] == 'activation_started':
                predecessor_journal.write_bytes(predecessor_journal.read_bytes() + b'\n')

        with (patch.object(staged_resume, 'write_json', side_effect=write_then_edit_predecessor),
              patch.object(self.organizer.ml, 'setActive') as active,
              patch.object(self.organizer.ml, 'setPriority') as priority,
              self.assertRaisesRegex(ValueError, 'claim or ancestry changed') as refusal):
            self.request(preview, request_id='resume-with-detached-claim')
        active.assert_not_called()
        priority.assert_not_called()
        self.assertTrue((first / RESUME_CLAIM).exists())
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_activation(before)
        self.restart_receipts()
        result = self.preview()
        self.assertIn('resume_claim_unverifiable', result['blockers'])
        self.assertNotIn('resume_token', result)

    def test_changed_expiry_journal_requires_manual_review(self):
        preview = self.interrupted_stage()
        expired_backup = self.expire_claim(preview)
        path = expired_backup / RESUME_JOURNAL
        record = json.loads(path.read_bytes())
        write_json(path, {**record, 'phase': 'activation_started'})
        self.restart_receipts()
        outcome = self.preview()
        self.assertEqual(outcome['blockers'], ['resume_claim_unverifiable'])
        self.assertNotIn('resume_token', outcome)

    def test_missing_durable_terminal_failure_keeps_claim_blocked(self):
        preview = self.interrupted_stage()
        with patch.object(self.store, 'complete'):
            self.expire_claim(preview)
        self.restart_receipts()
        self.assertEqual(self.store['resume-expired']['status'], 'unknown')
        outcome = self.preview()
        self.assertEqual(outcome['blockers'], ['resume_already_claimed'])
        self.assertNotIn('resume_token', outcome)

    def test_expiry_journal_write_failure_does_not_release_claim(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        deadline = int(preview['resume_token'].split('.')[1])
        claim = self.original_backup / RESUME_CLAIM
        original_write = staged_resume.write_json

        def partial_expiry_record(path, value):
            original_write(path, value)
            if value['phase'] == RESUME_EXPIRED_PHASE:
                raise OSError('Fixture lost durable expiry acknowledgement')

        with (patch.object(staged_resume, 'monotonic_ns', side_effect=lambda: deadline if claim.exists() else deadline - 1),
              patch.object(staged_resume, 'write_json', side_effect=partial_expiry_record),
              self.assertRaisesRegex(OSError, 'lost durable expiry acknowledgement') as refusal):
            self.request(preview)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_no_activation(before)
        self.restart_receipts()
        outcome = self.preview()
        self.assertEqual(outcome['blockers'], ['resume_already_claimed'])
        self.assertNotIn('resume_token', outcome)

    def test_legacy_claim_cannot_be_renewed_even_with_expiry_records(self):
        self.interrupted_stage()
        checkpoint = self.original_backup / 'staged-update.json'
        record = json.loads(checkpoint.read_bytes())
        record.pop('state_proof_version', None)
        current = self.ops.snapshot()
        record['state_sha256'] = stage_state_digest(current)
        record['verified_revision'] = legacy_snapshot_revision(current)
        write_json(checkpoint, record)
        # Keep the stage confirmation intact while exercising the old claim format.
        (checkpoint.parent / 'staged-update.sha256').write_bytes(digest(checkpoint.read_bytes()).encode('ascii'))
        preview = self.preview()
        self.assertIn('resume_token', preview)
        expired_backup = self.expire_claim(preview)
        path = self.original_backup / RESUME_CLAIM
        legacy = json.loads(path.read_bytes())
        legacy['schema'] = 1
        for field in ('claim_backup_id', 'claim_backup_identity', 'claim_ancestry', 'resume_backup_identity'):
            legacy.pop(field)
        write_json(path, legacy)
        write_json(expired_backup / RESUME_JOURNAL, {**legacy, 'phase': RESUME_EXPIRED_PHASE})
        self.restart_receipts()
        outcome = self.preview()
        self.assertEqual(outcome['blockers'], ['resume_already_claimed'])
        self.assertNotIn('resume_token', outcome)

    def test_exception_after_first_possible_native_setter_cannot_release_claim(self):
        preview = self.interrupted_stage()
        with (patch.object(self.organizer.ml, 'setPriority', side_effect=staged_resume._ResumeApprovalExpired),
              self.assertRaisesRegex(ValueError, 'approval expired') as refusal):
            self.request(preview)
        failure = refusal.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        folder = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((folder / RESUME_JOURNAL).read_bytes())['phase'], 'activation_started')
        self.restart_receipts()
        outcome = self.preview()
        self.assertEqual(outcome['blockers'], ['resume_already_claimed'])
        self.assertNotIn('resume_token', outcome)
