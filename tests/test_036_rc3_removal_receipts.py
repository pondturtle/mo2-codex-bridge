"""Persist metadata-only removal outcomes and preserve earlier receipt formats."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mo2_codex_bridge import job_store


BACKUP_ID = '20261210-174500-102030ab'
MOD = 'Disposable fixture'
PREVIOUS_PARAMS = {'mod': MOD, 'expected_profile': 'Test', 'expected_revision': 'a' * 64}
CURRENT_PARAMS = {**PREVIOUS_PARAMS, 'expected_removal_scope': 'b' * 64}
RECOVERY_FLAGS = {'payload_backup_created': False, 'restoring_mod_files_requires_user_backup': True}


class RemovalReceiptsTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.store = job_store.JobStore(self.root)
        self.backup = self.root / 'backups' / BACKUP_ID
        self.backup.mkdir(parents=True)

    def reserve_linked(self, params, job_id):
        job = {'action': 'remove_mod', 'status': 'running', 'job_id': job_id, 'params': params}
        self.store.reserve(job, mutation=True)
        self.store.link_backup(job, self.backup)
        return job

    def public_from_disk(self, job_id):
        return job_store.public_job(job_store.JobStore(self.root)[job_id])

    def test_metadata_only_flags_survive_compaction_of_a_completed_removal(self):
        job_id = 'rc3-compact-done'
        job = self.reserve_linked(CURRENT_PARAMS, job_id)
        result = {'removed': True, 'name': MOD, 'backup_id': BACKUP_ID, **RECOVERY_FLAGS,
                  'removed_plugins': ['fixture-' + str(index) + '.esp' for index in range(120)]}
        (self.backup / 'result.json').write_text(json.dumps({'action': 'remove_mod', 'result': result}),
                                                encoding='utf-8')
        job.update(status='done', result=result)
        with patch.object(job_store, 'RECEIPT_BYTES', 1024):
            self.store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        stored = self.public_from_disk(job_id)
        self.assertEqual(stored['status'], 'done')
        self.assertTrue(stored['receipt_compacted'])
        for key, value in RECOVERY_FLAGS.items():
            self.assertIs(stored['result'][key], value)
        self.assertEqual(stored['result']['receipt_details'], {'backup_id': BACKUP_ID, 'file': 'result.json'})
        self.assertFalse((self.backup / 'removed-mod').exists())
        recovered = job_store.JobStore(self.root).lookup(job_id, 'remove_mod', CURRENT_PARAMS)
        self.assertEqual(job_store.public_job(recovered), stored)

    def test_metadata_only_flags_survive_compaction_of_a_partial_removal(self):
        job_id = 'rc3-compact-failure'
        job = self.reserve_linked(CURRENT_PARAMS, job_id)
        failure = {'message': 'Removal stopped', 'changes_may_have_occurred': True, 'backup_id': BACKUP_ID,
                   'recovery_details': {'stage': 'verifying-removal-saved-state', **RECOVERY_FLAGS,
                                        'history': ['fixture stage evidence'] * 140}}
        (self.backup / 'error.json').write_text(json.dumps(failure), encoding='utf-8')
        job.update(status='failed', failure=failure)
        with patch.object(job_store, 'RECEIPT_BYTES', 1024):
            self.store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        stored = self.public_from_disk(job_id)
        self.assertEqual(stored['status'], 'failed')
        self.assertTrue(stored['receipt_compacted'])
        self.assertTrue(stored['failure']['changes_may_have_occurred'])
        self.assertEqual(stored['failure']['recovery_details'], {
            'stage': 'verifying-removal-saved-state', **RECOVERY_FLAGS,
        })
        self.assertEqual(stored['failure']['receipt_details'], {'backup_id': BACKUP_ID, 'file': 'error.json'})
        self.assertFalse((self.backup / 'removed-mod').exists())

    def test_legacy_receipt_and_original_request_replay_survive_payload_cleanup(self):
        job_id = 'rc2-done'
        self.reserve_linked(PREVIOUS_PARAMS, job_id)
        payload = self.backup / 'removed-mod'
        payload.mkdir()
        old_file = payload / 'test.ini'
        old_file.write_bytes(b'old disposable payload')
        # Reproduce the old durable outcome without asking the RC3 writer to
        # create any of its former fields or operation phases.
        result = {'name': MOD, 'removed': True, 'backup_id': BACKUP_ID,
                  'removal_backup_verified': True, 'mod_files_backup': str(payload)}
        outcome = {'job_id': job_id, 'action': 'remove_mod', 'status': 'done', 'result': result,
                   'phase_timings_ms': {'preserving-removal-backup': 42.5, 'rechecking-removal-backup': 2.5}}
        path = self.store._file(job_id)
        terminal = dict(json.loads(path.read_bytes()), state='terminal', outcome=outcome)
        path.write_text(json.dumps(terminal), encoding='utf-8')
        recorded = path.read_bytes()
        self.assertEqual(self.public_from_disk(job_id), outcome)
        old_file.unlink()
        payload.rmdir()
        restarted = job_store.JobStore(self.root)
        self.assertEqual(job_store.public_job(restarted.lookup(job_id, 'remove_mod', PREVIOUS_PARAMS)), outcome)
        with self.assertRaisesRegex(ValueError, 'already belongs'):
            restarted.lookup(job_id, 'remove_mod', CURRENT_PARAMS)
        with self.assertRaisesRegex(ValueError, 'already reserved'):
            restarted.reserve({'job_id': job_id, 'action': 'remove_mod', 'params': PREVIOUS_PARAMS}, mutation=True)
        self.assertEqual(path.read_bytes(), recorded)
        self.assertFalse(payload.exists())

    def test_interrupted_legacy_removal_with_a_link_remains_unknown_after_restart(self):
        job_id = 'rc2-interrupted'
        self.reserve_linked(PREVIOUS_PARAMS, job_id)
        recovered = self.public_from_disk(job_id)
        self.assertEqual(recovered['backup_id'], BACKUP_ID)
        self.assertEqual(recovered['status'], 'unknown')
        self.assertTrue(recovered['pending'])
        self.assertTrue(recovered['recovery_required'])
        self.assertNotIn('operation_phase', recovered)
        self.assertFalse((self.backup / 'removed-mod').exists())

    def test_old_copy_phases_cannot_be_started_by_a_current_removal(self):
        job_id = 'rc3-no-old-copy-phases'
        job = self.reserve_linked(CURRENT_PARAMS, job_id)
        for obsolete in ('preserving-removal-backup', 'rechecking-removal-backup'):
            self.store.report_phase(job, obsolete)
            self.assertNotIn('operation_phase', job_store.public_job(job))


if __name__ == '__main__':
    unittest.main()
