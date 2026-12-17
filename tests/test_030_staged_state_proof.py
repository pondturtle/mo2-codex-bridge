"""Checkpoint compatibility and fresh approval after unrelated Nexus metadata changes."""

import json
from types import SimpleNamespace
from unittest.mock import patch

import test_028_resume_claim as expiry
import test_operation_fixes as fixtures
import test_staged_update_resume as resume_fixtures
from mo2_codex_bridge import operations, staged_resume
from mo2_codex_bridge.common import atomic_write, digest, legacy_snapshot_revision, write_json
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.staged_recovery import RESUME_CLAIM, RESUME_JOURNAL, stage_state_digest


class StagedStateProofTests(fixtures.OperationFixture):
    make_plain_archive = resume_fixtures.StagedResumeTests.make_plain_archive
    interrupted_stage = resume_fixtures.StagedResumeTests.interrupted_stage
    restart_receipts = resume_fixtures.StagedResumeTests.restart_receipts
    preview = resume_fixtures.StagedResumeTests.preview
    request = resume_fixtures.StagedResumeTests.request
    assert_no_activation = resume_fixtures.StagedResumeTests.assert_no_activation
    expire_claim = expiry.StagedResumeExpiryTests.expire_claim

    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.make_plain_archive()

    def metadata(self, name, version):
        self.organizer.ml.mods[name].newestVersion = lambda: SimpleNamespace(displayString=lambda: version)

    def checkpoint_path(self):
        return self.original_backup / 'staged-update.json'

    def assert_blocked(self, reason):
        before = self.ops.snapshot()
        observed = self.preview()
        self.assertEqual(observed['status'], 'manual_review')
        self.assertEqual(observed['blockers'], [reason])
        self.assertNotIn('resume_token', observed)
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_no_activation(before)

    def test_interrupted_update_resumes_after_unrelated_available_version_changes(self):
        original_preview = self.interrupted_stage()
        checkpoint_raw = self.checkpoint_path().read_bytes()
        checkpoint = json.loads(checkpoint_raw)
        self.metadata('A', '2.0')
        fresh = self.preview()
        self.assertEqual(fresh['status'], 'verified_stage')
        self.assertEqual(checkpoint['state_proof_version'], 2)
        self.assertEqual(fresh['expected_revision'], original_preview['expected_revision'])
        self.assertEqual(fresh['expected_revision'], self.ops.snapshot()['revision'])
        self.assertNotEqual(fresh['resume_token'], original_preview['resume_token'])

        completed = self.request(original_preview)
        self.assertTrue(completed['update_activated'])
        self.assertTrue(completed['previous_mod_preserved'])
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertFalse(self.ops.is_active('B'))
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(self.checkpoint_path().read_bytes(), checkpoint_raw)
        claim = json.loads((self.original_backup / RESUME_CLAIM).read_bytes())
        self.assertEqual(claim['revision'], checkpoint['verified_revision'])
        self.assertEqual(claim['approval_revision'], fresh['expected_revision'])
        self.restart_receipts()
        self.assertEqual(self.preview()['status'], 'completed')

    def test_fresh_inspection_cannot_reuse_old_token_with_new_revision(self):
        old = self.interrupted_stage()
        with patch.object(operations, 'VERSION', 'fixture-next-version'):
            before = self.ops.snapshot()
            with self.assertRaisesRegex(ValueError, 'Profile or state changed'):
                self.request(old, request_id='resume-stale-revision')
            with self.assertRaises(ValueError) as stale:
                self.request(old, request_id='resume-stale-token', expected_revision=before['revision'])
            self.assertIn('approval does not match', str(stale.exception))
            self.assertFalse(stale.exception.bridge_failure['changes_may_have_occurred'])
            self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
            self.assert_no_activation(before)
            self.assertEqual(self.preview()['status'], 'verified_stage')

    def test_participant_notice_change_during_resume_planning_keeps_native_setters_untouched(self):
        approved = self.interrupted_stage()
        plan = staged_resume._plan_update_activation

        def finish_plan_with_refreshed_metadata(*args):
            result = plan(*args)
            self.metadata('B', '2.0')
            return result

        with (patch.object(staged_resume, '_plan_update_activation', side_effect=finish_plan_with_refreshed_metadata),
              patch.object(self.organizer.ml, 'setActive') as activate,
              patch.object(self.organizer.ml, 'setPriority') as priority,
              self.assertRaisesRegex(ValueError, 'Profile or staged state changed before activation') as refusal):
            self.request(approved)
        activate.assert_not_called()
        priority.assert_not_called()
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_blocked('saved_stage_state_changed')

    def test_unrelated_notice_change_between_backup_and_restore_does_not_break_resume(self):
        approved = self.interrupted_stage()
        inspect = staged_resume._inspect_staged_update

        def finish_with_refreshed_metadata(*args, **kwargs):
            self.metadata('A', '2.0')
            return inspect(*args, **kwargs)

        with patch.object(staged_resume, '_inspect_staged_update', side_effect=finish_with_refreshed_metadata):
            completed = self.request(approved)
        self.assertTrue(completed['update_activated'])
        self.restart_receipts()
        self.assertEqual(self.preview()['status'], 'completed')

    def test_notice_after_initial_backup_write_cannot_break_checkpoint_link(self):
        def write_before_notice(path, value):
            atomic_write(path, value)
            self.metadata('A', '2.0')

        with patch.object(operations, 'atomic_write', side_effect=write_before_notice):
            approved = self.interrupted_stage()
        self.assertEqual(approved['status'], 'verified_stage')
        before = json.loads((self.original_backup / 'before.json').read_bytes())
        journal = json.loads(self.checkpoint_path().read_bytes())
        self.assertEqual(journal['before_revision'], before['revision'])
        self.assertEqual(before['revision'], legacy_snapshot_revision(before))
        self.assertEqual(before['mods'][0]['latest_known_version'], '1.0')
        self.assertTrue(self.request(approved)['update_activated'])

    def test_expiry_with_metadata_change_keeps_ancestry_and_requires_fresh_approval(self):
        self.interrupted_stage()
        self.metadata('A', '2.0')
        fresh = self.preview()
        self.assertEqual(fresh['status'], 'verified_stage')
        expired_backup = self.expire_claim(fresh)
        claim = self.original_backup / RESUME_CLAIM
        journal = expired_backup / RESUME_JOURNAL
        original_bytes = claim.read_bytes(), journal.read_bytes()

        self.metadata('A', '3.0')
        self.restart_receipts()
        self.ops.resume_token_key = b'fresh test session'.ljust(32, b'!')
        newer = self.preview()
        self.assertEqual(newer['status'], 'verified_stage')
        self.assertEqual(newer['expected_revision'], fresh['expected_revision'])
        self.assertNotEqual(newer['resume_token'], fresh['resume_token'])
        completed = self.request(newer, request_id='resume-fresh')
        self.assertTrue(completed['update_activated'])
        self.assertEqual((claim.read_bytes(), journal.read_bytes()), original_bytes)
        successor = json.loads((expired_backup / RESUME_CLAIM).read_bytes())
        self.assertEqual(successor['revision'], json.loads(original_bytes[0])['revision'])
        self.assertEqual(successor['approval_revision'], newer['expected_revision'])
        self.restart_receipts()
        self.assertEqual(self.preview()['status'], 'completed')

    def test_real_state_drift_still_blocks_even_with_unrelated_version_refresh(self):
        self.interrupted_stage()
        self.metadata('A', '2.0')
        a = self.organizer.ml.mods['A']
        with patch.object(a, 'version', return_value=SimpleNamespace(displayString=lambda: 'installed-2.0')):
            self.assert_blocked('saved_stage_state_changed')
        with patch.dict(self.available['Child.esp'], {'origin': 'B'}):
            self.assert_blocked('saved_stage_state_changed')
        with patch.object(self.organizer.pl, 'priority', side_effect=lambda n: 1 if n == 'Master.esm' else 0):
            self.assert_blocked('saved_stage_state_changed')
        self.organizer.ml.active.discard('A')
        try:
            self.assert_blocked('saved_stage_state_changed')
        finally:
            self.organizer.ml.active.add('A')

    def test_original_and_replacement_available_version_are_still_bound(self):
        self.interrupted_stage()
        for name in ('B', 'Replacement'):
            with self.subTest(name=name), patch.object(self.organizer.ml.mods[name], 'newestVersion') as version:
                version.return_value = SimpleNamespace(displayString=lambda: '2.0')
                self.assert_blocked('saved_stage_state_changed')

    def test_unrelated_version_refresh_never_hides_saved_profile_bytes_changed(self):
        self.interrupted_stage()
        self.metadata('A', '2.0')
        plugins = self.root / 'profile/plugins.txt'
        plugins.write_bytes(plugins.read_bytes() + b'# External edit\r\n')
        self.assert_blocked('saved_profile_files_changed')

    def test_unrelated_version_refresh_never_hides_staged_file_changed(self):
        self.interrupted_stage()
        self.metadata('A', '2.0')
        (self.root / 'mods/Replacement/options.ini').write_bytes(b'changed\n')
        self.assert_blocked('staged_payload_reverification_failed')

    def test_legacy_proof_still_requires_exact_historical_revision_and_digest(self):
        self.interrupted_stage()
        path = self.checkpoint_path()
        journal = json.loads(path.read_bytes())
        journal.pop('state_proof_version', None)
        current = self.ops.snapshot()
        journal['state_sha256'] = stage_state_digest(current)
        journal['verified_revision'] = legacy_snapshot_revision(current)
        write_json(path, journal)
        legacy = path.read_bytes()
        # Emulate an intact confirmation for the historical state digest.
        (path.parent / 'staged-update.sha256').write_bytes(digest(legacy).encode('ascii'))
        self.assertEqual(self.preview()['status'], 'verified_stage')
        with patch.object(self.organizer.ml.mods['A'], 'newestVersion',
                          return_value=SimpleNamespace(displayString=lambda: '2.0')):
            self.assert_blocked('saved_stage_state_changed')
        self.assertEqual(path.read_bytes(), legacy)
        self.assertTrue(self.request(self.preview())['update_activated'])
        self.assertEqual(path.read_bytes(), legacy)
        self.assertNotIn('approval_revision', json.loads((self.original_backup / RESUME_CLAIM).read_bytes()))
        self.restart_receipts()
        self.assertEqual(self.preview()['status'], 'completed')

    def test_new_checkpoint_survives_version_only_upgrade_with_fresh_approval(self):
        original = self.interrupted_stage()
        self.restart_receipts()
        self.ops.resume_token_key = b'upgraded bridge session'.ljust(32, b'!')
        with patch.object(operations, 'VERSION', 'fixture-next-version'):
            current = self.preview()
            self.assertEqual(current['status'], 'verified_stage')
            self.assertNotEqual(current['expected_revision'], original['expected_revision'])
            self.assertNotEqual(current['resume_token'], original['resume_token'])
            self.assertTrue(self.request(current)['update_activated'])

    def test_unknown_or_malformed_proof_version_does_not_fall_back_to_legacy(self):
        self.interrupted_stage()
        path = self.checkpoint_path()
        journal = json.loads(path.read_bytes())
        for version in (3, True, '2'):
            with self.subTest(version=version):
                write_json(path, {**journal, 'state_proof_version': version})
                self.assert_blocked('verified_checkpoint_invalid')
