"""Offline recovery history fixtures using the normal mutation receipt store."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from mo2_codex_bridge.common import digest, write_json
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge import managed_operations, recovery_history
from mo2_codex_bridge.staged_recovery import RESUME_ACTION, RESUME_CLAIM, RESUME_JOURNAL
import test_operation_fixes as fixtures


class RecoveryHistoryTests(unittest.TestCase):
    def setUp(self):
        fixture = TemporaryDirectory()
        self.addCleanup(fixture.cleanup)
        self.root = Path(fixture.name)
        self.backups = self.root / 'backups'
        self.backups.mkdir()
        self.jobs = JobStore(self.root)
        self.ops = SimpleNamespace(data=self.root, recovery_job=self.jobs.cached_for_recovery)
        self.sequence = 0

    def add_backup(self, *, status='unknown', original='Artifact', replacement='Artifact Update',
                   profile='Test', phase='verified', activate=True, action='update_archive',
                   write_checkpoint=True, complete_result=None):
        self.sequence += 1
        job_id = f'update-{self.sequence}'
        backup_id = f'20261205-093000-{self.sequence:08x}'
        backup = self.backups / backup_id
        backup.mkdir()
        root = str(self.root / 'not-a-real-mod-directory')
        old = {'name': original, 'path': str(Path(root) / original), 'active': True, 'priority': 0}
        new = {'name': replacement, 'path': str(Path(root) / replacement), 'active': False, 'priority': 1}
        before = {
            'bridge_version': '0.3.0', 'profile': profile, 'paths': {'mods': root},
            'mods': [{**old, 'foreign': False, 'overwrite': False, 'separator': False}],
        }
        before['revision'] = digest(json.dumps(before, sort_keys=True).encode())
        write_json(backup / 'before.json', before)
        if write_checkpoint:
            write_json(backup / 'staged-update.json', {
                'schema': 1, 'action': action, 'backup_id': backup_id, 'phase': phase,
                'before_revision': before['revision'], 'original': old, 'replacement': new,
                'activate_update': activate, 'verified_revision': 'b' * 64,
                'proof': {'payload_sha256': 'a' * 64},
                'untrusted_private_notes': 'must not appear',
            })
        job = {'job_id': job_id, 'action': action, 'status': 'running', 'params': {}}
        self.jobs.reserve(job, mutation=True)
        self.jobs.link_backup(job, backup)
        if status == 'failed':
            job.update(status='failed', failure={'backup_id': backup_id, 'message': 'must not appear'})
            self.jobs.complete(job)
        if status == 'done':
            job.update(status='done', result={'backup_id': backup_id, **(complete_result or {})})
            self.jobs.complete(job)
        return backup, job_id

    def history(self, **params):
        self.ops.recovery_job = JobStore(self.root).cached_for_recovery
        return recovery_history.search_recovery_history(self.ops, params)

    def test_exact_case_insensitive_mod_and_profile_and_newest_first(self):
        first, _ = self.add_backup()
        self.add_backup(profile='Test copy')
        newest, _ = self.add_backup(original='New Artifact', replacement='Artifact', phase='staged')
        self.add_backup(original='Artifact copy', replacement='Artifact copy update')
        result = self.history(mod='arTIFact', profile='TEST')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual([row['backup_id'] for row in result['history']], [newest.name, first.name])
        self.assertEqual(result['history'][0]['original'], 'New Artifact')
        self.assertEqual(result['history'][0]['replacement'], 'Artifact')
        self.assertEqual(result['history'][0]['phase'], 'staged')
        self.assertEqual(self.history(mod='Arti')['history'], [])

    def test_claim_survives_restart_and_returns_metadata_only(self):
        backup, job_id = self.add_backup()
        contents = {path.name: path.read_bytes() for path in backup.iterdir()}
        result = self.history(mod='Artifact Update')
        self.assertEqual(result['history'], [{
            'job_id': job_id, 'backup_id': backup.name, 'profile': 'Test', 'original': 'Artifact',
            'replacement': 'Artifact Update', 'phase': 'verified', 'job_status': 'unknown',
            'disposition': 'checkpoint_recorded',
            'next_read_only_check': {'action': 'inspect_staged_update', 'params': {'job_id': job_id}},
        }])
        self.assertEqual({path.name: path.read_bytes() for path in backup.iterdir()}, contents)
        self.assertNotIn(str(self.root), json.dumps(result))
        self.assertNotIn('must not appear', json.dumps(result))

    def test_ignores_completed_activations_and_non_update_jobs(self):
        self.add_backup(status='done', phase='completed', complete_result={'update_activated': True})
        self.add_backup(status='unknown', phase='completed')
        self.add_backup(status='done', phase='verified', complete_result={'update_activated': True})
        self.add_backup(action='install_archive')
        staged, _ = self.add_backup(status='done', activate=False)
        failed, _ = self.add_backup(status='failed', phase='activation_started')
        result = self.history(profile='Test')
        self.assertEqual(result['status'], 'ok')
        self.assertEqual([(row['backup_id'], row['job_status']) for row in result['history']],
                         [(failed.name, 'failed'), (staged.name, 'done')])
        self.assertNotIn('must not appear', json.dumps(result))

    def test_legacy_job_matches_profile_only_without_inferred_mod(self):
        backup, job_id = self.add_backup(status='failed', write_checkpoint=False)
        row, = self.history(profile='Test')['history']
        self.assertEqual(row['backup_id'], backup.name)
        self.assertEqual(row['disposition'], 'checkpoint_missing')
        self.assertIsNone(row['original'])
        self.assertIsNone(row['replacement'])
        self.assertEqual(row['next_read_only_check'], {'tool': 'mo2_job', 'params': {'job_id': job_id}})
        result = self.history(mod='Artifact', profile='Test')
        self.assertEqual(result['history'], [])
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['coverage']['legacy_mod_identity_unavailable'], 1)

    def test_ambiguous_backup_links_and_changed_journals_are_excluded(self):
        authentic, authentic_job_id = self.add_backup()
        forged, _ = self.add_backup()
        write_json(forged / 'job.json', {
            'schema': 1, 'job_id': authentic_job_id, 'action': 'update_archive', 'backup_id': forged.name,
        })
        changed, _ = self.add_backup()
        checkpoint_path = changed / 'staged-update.json'
        checkpoint = json.loads(checkpoint_path.read_bytes())
        checkpoint['before_revision'] = '0' * 64
        write_json(checkpoint_path, checkpoint)
        malformed, _ = self.add_backup()
        (malformed / 'job.json').write_bytes(b'{"schema": 1, "schema": 1}')
        result = self.history(mod='Artifact')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['coverage']['unreadable_backups'], 3)
        self.assertEqual([row['backup_id'] for row in result['history']], [authentic.name])

    def test_duplicate_or_substituted_snapshot_names_are_excluded(self):
        backup, _ = self.add_backup()
        before_path = backup / 'before.json'
        before = json.loads(before_path.read_bytes())
        before['mods'].append({**before['mods'][0], 'name': 'ARTIFACT'})
        before.pop('revision')
        before['revision'] = digest(json.dumps(before, sort_keys=True).encode())
        write_json(before_path, before)
        checkpoint_path = backup / 'staged-update.json'
        checkpoint = json.loads(checkpoint_path.read_bytes())
        checkpoint['before_revision'] = before['revision']
        write_json(checkpoint_path, checkpoint)
        result = self.history(mod='Artifact')
        self.assertEqual(result['history'], [])
        self.assertEqual(result['coverage']['unreadable_backups'], 1)

    def test_unlinked_backup_is_partial_without_guessing_from_a_snapshot(self):
        backup, _ = self.add_backup()
        (backup / 'job.json').unlink()
        result = self.history(profile='Test')
        self.assertEqual(result['status'], 'partial')
        self.assertEqual(result['coverage']['unlinked_backups'], 1)
        self.assertEqual(result['history'], [])

    def test_interrupted_resume_remains_visible_and_verified_completion_hides_original(self):
        source, source_id = self.add_backup()
        resume, resume_id = self.add_backup(action=RESUME_ACTION, write_checkpoint=False)
        claim = {
            'schema': 1, 'action': RESUME_ACTION, 'phase': 'activation_claimed',
            'job_id': source_id, 'backup_id': source.name,
            'checkpoint_sha256': digest((source / 'staged-update.json').read_bytes()),
            'revision': 'b' * 64, 'payload_sha256': 'a' * 64,
            'resume_job_id': resume_id, 'resume_backup_id': resume.name,
        }
        write_json(source / RESUME_CLAIM, claim)
        row, = self.history(mod='Artifact')['history']
        self.assertEqual(row['disposition'], 'resume_needs_review')
        self.assertEqual(row['blocker'], 'resume_already_claimed')
        self.assertEqual(row['resume_job_id'], resume_id)
        self.assertEqual(row['resume_backup_id'], resume.name)
        write_json(resume / RESUME_JOURNAL, {**claim, 'phase': 'completed'})
        job = self.jobs[resume_id]
        job.update(status='done', result={
            'backup_id': resume.name, 'original_job_id': source_id, 'original_backup_id': source.name,
            'resume_job_id': resume_id, 'resume_backup_id': resume.name, 'name': 'Artifact Update',
            'active': True, 'previous_mod_active': False, 'previous_mod_preserved': True,
            'update_activated': True, 'payload_sha256': 'a' * 64,
        })
        self.jobs.complete(job)
        self.assertEqual(self.history(mod='Artifact')['history'], [])

    def test_corrupt_resume_claim_reports_manual_review_without_a_secondary_id(self):
        backup, _ = self.add_backup()
        write_json(backup / RESUME_CLAIM, {'resume_job_id': 'an-unverified-id'})
        row, = self.history(mod='Artifact')['history']
        self.assertEqual(row['disposition'], 'resume_needs_review')
        self.assertEqual(row['blocker'], 'resume_claim_unverifiable')
        self.assertNotIn('resume_job_id', row)

    def test_cardinality_scan_and_file_read_limits_are_explicit(self):
        self.add_backup()
        self.add_backup()
        newest, _ = self.add_backup()
        result = self.history(profile='Test', limit=1)
        self.assertEqual(result['status'], 'partial')
        self.assertEqual([row['backup_id'] for row in result['history']], [newest.name])
        self.assertTrue(result['coverage']['more_matches'])
        with patch.object(recovery_history, '_BACKUP_LIMIT', 1):
            result = self.history(profile='Test')
        self.assertTrue(result['coverage']['scan_limit_reached'])
        self.assertFalse(result['coverage']['more_matches'])
        self.assertEqual(result['coverage']['backups_scanned'], 1)
        with patch.object(recovery_history, '_ENTRY_LIMIT', 1):
            result = self.history(profile='Test')
        self.assertTrue(result['coverage']['scan_limit_reached'])
        self.assertEqual(result['coverage']['backups_scanned'], 1)
        with patch.object(recovery_history, '_READ_LIMIT', 1):
            result = self.history(profile='Test')
        self.assertTrue(result['coverage']['read_limit_reached'])
        self.assertEqual(result['history'], [])

    def test_unsafe_parameters_and_unavailable_store(self):
        for params in ({}, {'mod': '../Artifact'}, {'profile': 'Test', 'limit': True},
                       {'profile': 'Test', 'limit': 51}, {'profile': 'Test', 'all': True}):
            with self.subTest(params=params), self.assertRaises(ValueError):
                self.history(**params)
        self.ops.recovery_job = None
        result = recovery_history.search_recovery_history(self.ops, {'profile': 'Test'})
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'job_store_unavailable')


class RecoveryHistoryUpdateTests(fixtures.OperationFixture):
    def test_normal_archive_checkpoint_uses_current_history_schema_after_restart(self):
        class AbruptExit(BaseException):
            pass

        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=new\n')
        before = self.ops.snapshot()
        params = {'mod': 'B', 'name': 'Replacement', 'archive': str(self.archive),
                  'activate_update': True, 'expected_profile': before['profile'],
                  'expected_revision': before['revision']}
        job = {'job_id': 'normal-update', 'action': 'update_archive', 'status': 'running', 'params': params}
        store = JobStore(self.ops.data)
        store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda path: store.link_backup(job, path)
        with (patch.object(managed_operations, 'plan_activation', side_effect=AbruptExit),
              self.assertRaises(AbruptExit)):
            self.ops.dispatch('update_archive', params)
        after = self.ops.snapshot()
        self.ops.recovery_job = JobStore(self.ops.data).cached_for_recovery
        history = recovery_history.search_recovery_history(self.ops, {'mod': 'replacement'})
        row, = history['history']
        self.assertEqual(row['job_id'], 'normal-update')
        self.assertEqual(row['job_status'], 'unknown')
        self.assertEqual(row['phase'], 'verified')
        self.assertEqual(row['profile'], before['profile'])
        self.assertEqual(self.ops.snapshot(), after)
        self.assertEqual(len(self.install_calls), 1)


if __name__ == '__main__':
    unittest.main()
