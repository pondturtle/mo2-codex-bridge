"""Read-only staged recovery with real receipts and disposable MO2 fixtures."""

import json
from pathlib import Path
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import test_bridge
from mo2_codex_bridge.archive_worker import archive_identity
from mo2_codex_bridge.common import digest, write_json
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.nexus_archive import _root
from mo2_codex_bridge.staged_payload import capture_staged_payload
from mo2_codex_bridge.staged_recovery import stage_state_digest, staged_profile_hashes


_JOB = 'test-update-staging'
_UPDATE = 'update_archive'
_REPLACEMENT = 'Staged replacement'
_BACKUP = '20261203-123000-1234abcf'


class StagedRecoveryPreviewTests(unittest.TestCase):
    setUp_bridge = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def setUp(self):
        self.setUp_bridge()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.before = self.ops.snapshot()
        self.job = {'job_id': _JOB, 'status': 'running', 'action': _UPDATE, 'params': {}}
        self.store.reserve(self.job, mutation=True)
        self.backup = self.ops.data / 'backups' / _BACKUP
        self.backup.mkdir(parents=True)
        write_json(self.backup / 'before.json', self.before)
        self.store.link_backup(self.job, self.backup)
        self.archive = self.root / 'downloads' / 'recovery.zip'
        self.relative = 'textures/placeholder.dds'
        payload = b'Disposable identical archive and installed payload'
        with ZipFile(self.archive, 'w') as bundle:
            bundle.writestr(self.relative, payload)
        self.staged = Path(self.organizer.createMod(_REPLACEMENT).absolutePath())
        self.payload = self.staged / self.relative
        self.payload.parent.mkdir()
        self.payload.write_bytes(payload)
        self.source = archive_identity(self.archive)
        self.journal = self.backup / 'staged-update.json'

    def write_checkpoint(self, *, phase='verified', activate=True):
        current = self.ops.snapshot()

        def row(snapshot, name):
            value = next(r for r in snapshot['mods'] if r['name'] == name)
            return {key: value[key] for key in ('name', 'path', 'active', 'priority')}

        original = row(self.before, 'A')
        replacement = row(current, _REPLACEMENT)
        write_json(self.journal, {'schema': 1, 'action': _UPDATE, 'backup_id': _BACKUP, 'phase': phase,
                                  'before_revision': self.before['revision'], 'original': original,
                                  'replacement': replacement, 'activate_update': activate,
                                  'archive_sha256': self.source['sha256'],
                                  'original_identity': _root(Path(original['path']))[1],
                                  'verified_revision': current['revision'],
                                  'state_sha256': stage_state_digest(current),
                                  'saved_profile_hashes': staged_profile_hashes(current),
                                  'proof': capture_staged_payload(self.archive, self.source, self.staged)})

    def finish_staged(self):
        self.job.update(status='done', result={'installed': True, 'name': _REPLACEMENT, 'active': False,
                                               'previous_mod': 'A', 'update_activated': False,
                                               'backup_id': _BACKUP})
        self.store.complete(self.job)

    def restart(self):
        self.ops.recovery_job = JobStore(self.ops.data).get

    def inspect(self):
        return self.ops.dispatch('inspect_staged_update', {'job_id': _JOB})

    def assert_manual(self, blocker):
        result = self.inspect()
        self.assertEqual(result['status'], 'manual_review')
        self.assertEqual(result['blockers'], [blocker])
        self.assertFalse(result['verified'])
        self.assertFalse(result['eligible_for_resume_review'])

    def test_interrupted_verified_stage_survives_restart_without_writes(self):
        self.write_checkpoint()
        self.restart()
        self.assertEqual(self.ops.recovery_job(_JOB)['status'], 'unknown')
        before = {path: digest(path.read_bytes()) for path in self.root.rglob('*') if path.is_file()}
        result = self.inspect()
        self.assertEqual(result['status'], 'verified_stage')
        self.assertTrue(result['verified'])
        self.assertTrue(result['eligible_for_resume_review'])
        self.assertEqual(result['archive_sha256'], self.source['sha256'])
        self.assertEqual(result['file_count'], 1)
        self.assertEqual(result['replacement']['name'], _REPLACEMENT)
        self.assertEqual(result['original']['name'], 'A')
        after = {path: digest(path.read_bytes()) for path in self.root.rglob('*') if path.is_file()}
        self.assertEqual(before, after)

    def test_successful_staging_is_verified_only_with_terminal_receipt(self):
        self.organizer.ml.setPriority(_REPLACEMENT, 0)
        self.write_checkpoint(activate=False)
        self.finish_staged()
        self.restart()
        result = self.inspect()
        self.assertEqual(result['status'], 'staged_only')
        self.assertTrue(result['verified'])
        self.assertFalse(result['eligible_for_resume_review'])
        self.assertEqual(result['replacement']['priority'], 0)

    def test_stage_only_claim_without_terminal_receipt_needs_review(self):
        self.write_checkpoint(activate=False)
        self.restart()
        self.assert_manual('staging_completion_unconfirmed')

    def test_stage_only_receipt_does_not_authorize_another_replacement(self):
        self.write_checkpoint(activate=False)
        self.finish_staged()
        self.job['result']['name'] = 'Different mod'
        self.assert_manual('staging_completion_unconfirmed')

    def test_verified_failed_receipt_still_retains_exact_backup_link(self):
        self.write_checkpoint()
        self.job.update(status='failed', failure={'backup_id': _BACKUP})
        self.store.complete(self.job)
        self.restart()
        self.assertEqual(self.inspect()['status'], 'verified_stage')

    def test_completed_requested_update_without_clear_outcome_is_not_interrupted(self):
        self.write_checkpoint()
        self.finish_staged()
        self.restart()
        with patch.object(self.ops.archive_verifier, 'run') as worker:
            self.assert_manual('activation_completion_unconfirmed')
        worker.assert_not_called()

    def test_legacy_job_without_checkpoint_needs_manual_review(self):
        self.restart()
        self.assert_manual('staging_checkpoint_missing')

    def test_job_still_running_is_not_read_as_interrupted(self):
        self.write_checkpoint()
        result = self.inspect()
        self.assertEqual(result['status'], 'job_in_progress')
        self.assertFalse(result['verified'])

    def test_unverified_phase_does_not_run_payload_verification(self):
        self.write_checkpoint(phase='staged')
        self.restart()
        with patch.object(self.ops.archive_verifier, 'run') as worker:
            self.assert_manual('staged_payload_not_verified')
        worker.assert_not_called()

    def test_activation_started_refuses_even_while_original_still_looks_active(self):
        self.write_checkpoint(phase='activation_started')
        self.restart()
        self.assert_manual('activation_already_started')

    def test_completed_checkpoint_is_not_reusable(self):
        self.write_checkpoint(phase='completed')
        self.restart()
        result = self.inspect()
        self.assertEqual(result['status'], 'completed')
        self.assertFalse(result['eligible_for_resume_review'])

    def test_corrupt_backup_link_and_snapshot_are_refused(self):
        self.write_checkpoint()
        self.finish_staged()
        link = self.backup / 'job.json'
        original_link = link.read_bytes()
        link.write_text('{"job_id":"different"}', encoding='utf-8')
        self.assert_manual('backup_link_invalid')
        link.write_bytes(original_link)
        (self.backup / 'before.json').write_text('{}', encoding='utf-8')
        self.assert_manual('verified_checkpoint_invalid')

    def test_active_profile_and_live_stage_changes_are_rejected(self):
        self.write_checkpoint()
        self.restart()
        with patch.object(self.organizer, 'profileName', return_value='Another profile'):
            self.assert_manual('profile_or_instance_changed')
        self.organizer.ml.setActive(_REPLACEMENT, True)
        self.assert_manual('saved_stage_state_changed')

    def test_original_directory_replacement_cannot_reuse_same_live_path(self):
        self.write_checkpoint()
        self.restart()
        original = self.root / 'mods' / 'A'
        original.rename(original.with_name('Displaced original'))
        original.mkdir()
        self.assert_manual('staged_mod_identity_changed')

    def test_payload_changes_are_rejected_even_with_same_live_snapshot(self):
        self.write_checkpoint()
        self.restart()
        previous = self.ops.snapshot()['revision']
        self.payload.write_bytes(b'changed replacement payload')
        self.assertEqual(self.ops.snapshot()['revision'], previous)
        self.assert_manual('staged_payload_reverification_failed')

    def test_profile_file_bytes_must_match_even_with_same_live_snapshot(self):
        self.write_checkpoint()
        self.restart()
        previous = self.ops.snapshot()['revision']
        profile_list = self.root / 'profile' / 'modlist.txt'
        profile_list.write_bytes(profile_list.read_bytes() + b'# External edit\n')
        self.assertEqual(self.ops.snapshot()['revision'], previous)
        with patch.object(self.ops.archive_verifier, 'run') as worker:
            self.assert_manual('saved_profile_files_changed')
        worker.assert_not_called()

    def test_archive_file_is_not_needed_after_a_proven_checkpoint(self):
        self.write_checkpoint()
        self.restart()
        self.archive.unlink()
        self.assertEqual(self.inspect()['status'], 'verified_stage')

    def test_checkpoint_mutation_during_worker_is_refused(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run

        def change_journal(*args):
            run(*args)
            record = json.loads(self.journal.read_bytes())
            record['phase'] = 'activation_started'
            write_json(self.journal, record)

        with patch.object(self.ops.archive_verifier, 'run', side_effect=change_journal):
            self.assert_manual('recovery_records_changed_during_verification')

    def test_worker_rechecks_profile_revision_after_verifying(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run

        def change_state(*args):
            run(*args)
            self.organizer.ml.setActive('B', False)

        with patch.object(self.ops.archive_verifier, 'run', side_effect=change_state):
            self.assert_manual('saved_stage_state_changed')

    def test_profile_disk_changes_during_worker_are_refused(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run
        profile_list = self.root / 'profile' / 'plugins.txt'

        def change_disk(*args):
            run(*args)
            profile_list.write_bytes(profile_list.read_bytes() + b'# External edit\n')

        with patch.object(self.ops.archive_verifier, 'run', side_effect=change_disk):
            self.assert_manual('saved_profile_files_changed')

    def test_preview_rejects_path_overrides_and_invalid_job_ids(self):
        for params in ({}, {'job_id': '../other'}, {'job_id': _JOB, 'backup_id': _BACKUP}):
            with self.subTest(params=params), self.assertRaisesRegex(ValueError, 'exact update_archive job_id'):
                self.ops.dispatch('inspect_staged_update', params)

    def test_stable_digest_only_ignores_bridge_version_and_derived_revision(self):
        before = {**self.before, 'bridge_version': 'one', 'revision': 'one'}
        later = {**self.before, 'bridge_version': 'two', 'revision': 'two'}
        self.assertEqual(stage_state_digest(before), stage_state_digest(later))
        later['profile'] = 'Different profile'
        self.assertNotEqual(stage_state_digest(before), stage_state_digest(later))
