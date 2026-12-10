"""Cleanup eligibility using real dispatch records and durable disposable receipts."""
from copy import deepcopy
import json
from unittest.mock import patch

from mo2_codex_bridge.common import digest, snapshot_for_backup
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.profile_usage import capture_removal_scope
from mo2_codex_bridge.recovery_retention_policy import retention_protection_reason
from test_operation_fixes import OperationFixture


class RecoveryRetentionPolicyTests(OperationFixture):
    def run_job(self, action='install_archive', *, old=True, **params):
        if action in {'install_archive', 'update_archive'}:
            params = {'name': 'New version', 'archive': str(self.archive), **params}
        elif action == 'remove_mod':
            params['expected_removal_scope'] = capture_removal_scope(self.ops, params['mod'])['revision']
        snapshot = self.ops.snapshot()
        params.update(expected_profile=snapshot['profile'], expected_revision=snapshot['revision'])
        store = JobStore(self.ops.data)
        job = {'action': action, 'job_id': 'install-or-remove-fixture-01', 'params': params, 'status': 'running'}
        store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
        new_date = '20251117-080500' if old else '20261210-063000'
        with patch('mo2_codex_bridge.operations.time.strftime', return_value=new_date):
            result = self.ops.dispatch(action, params)
        job.update(status='done', audit_recorded=True, result=result)
        store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        backup_id = result['backup_id']
        folder = self.ops.data / 'backups' / backup_id
        documents = {'journal': 'job.json', 'result': 'result.json', 'plan': 'archive-install-plan.json',
                     'before': 'before.json'}
        records = {key: json.loads((folder / name).read_bytes()) if (folder / name).is_file() else None
                   for key, name in documents.items()}
        return {'backup_id': backup_id, 'files': {path.name for path in folder.iterdir()},
                'receipt': json.loads(store._file(job['job_id']).read_bytes()), **records,
                'data_root': self.ops.data, 'game': 'skyrimse'}

    def assert_protected(self, evidence, reason, **changes):
        self.assertEqual(retention_protection_reason(**{**evidence, **changes}), reason)

    def test_old_successful_install_matches_durable_receipt_without_touching_source(self):
        evidence = self.run_job()
        self.assertTrue(evidence['backup_id'].startswith('20251117-'))
        self.assertIsNone(evidence['plan']['active'])
        self.assertFalse(evidence['result']['result']['active'])
        self.archive.unlink()
        self.assertIsNone(retention_protection_reason(**evidence))

    def test_explicit_active_priority_and_checksum_match_the_native_result(self):
        evidence = self.run_job(old=False, active=True, priority=1, expected_sha256=digest(self.archive.read_bytes()))
        self.assertTrue(evidence['result']['result']['active'])
        self.assertIsNone(retention_protection_reason(**evidence))
        self.assert_protected(evidence, 'install_plan_unverified',
                              plan={**evidence['plan'], 'expected_sha256': '0' * 64})

    def test_other_actual_operations_are_protected_regardless_of_terminal_result(self):
        self.make_disposable()
        evidence = self.run_job('remove_mod', mod='Disposable', acknowledge_shared_folder=True)
        self.assertTrue(evidence['result']['result']['removed'])
        self.assert_protected(evidence, 'other_recovery_operation')

    def test_unexpected_or_unproven_layout_is_protected(self):
        evidence = self.run_job()
        for extra in ('error.json', 'staged-update.json', 'metadata-identity-proof.json', 'payload', 'extra.esm'):
            with self.subTest(extra=extra):
                self.assert_protected(evidence, 'unexpected_backup_layout', files=evidence['files'] | {extra})
        self.assert_protected(evidence, 'unexpected_backup_layout', files=None)
        self.assert_protected(evidence, 'unexpected_backup_layout', files=evidence['files'] - {'saved-profile'})

    def test_exact_reverse_link_and_durable_identity_are_required(self):
        evidence = self.run_job()
        for key, value in (('backup_id', '20251117-080500-00000000'), ('job_id', 'another-install'),
                           ('schema', True), ('state', 'claimed'), ('fingerprint', '?'), ('action', 'update_archive')):
            with self.subTest(key=key):
                self.assert_protected(evidence, 'durable_success_unverified',
                                      receipt={**evidence['receipt'], key: value})
        self.assert_protected(evidence, 'durable_success_unverified', receipt=None)
        self.assert_protected(evidence, 'backup_link_unverified', journal=None)
        self.assert_protected(evidence, 'backup_link_unverified', journal={**evidence['journal'], 'job_id': '--'})

    def test_partial_failed_compact_or_ambiguous_success_is_protected(self):
        evidence = self.run_job()
        for key, value in (('status', 'failed'), ('receipt_compacted', True), ('audit_recorded', False),
                           ('job_id', 'another-install')):
            with self.subTest(key=key):
                receipt = deepcopy(evidence['receipt'])
                receipt['outcome'][key] = value
                self.assert_protected(evidence, 'durable_success_unverified', receipt=receipt)
        for key, value in (('installed', False), ('modlist_persisted', 1), ('persisted', False), ('active', 0),
                           ('priority', True), ('verified_files', ['modlist.txt']), ('pending', False)):
            with self.subTest(key=key):
                receipt, result = deepcopy(evidence['receipt']), deepcopy(evidence['result'])
                result['result'][key] = value
                receipt['outcome']['result'][key] = value
                self.assert_protected(evidence, 'durable_success_unverified', result=result, receipt=receipt)
        renamed = {**evidence['result'], 'result': {**evidence['result']['result'], 'name': 'Different mod'}}
        self.assert_protected(evidence, 'durable_success_unverified', result=renamed)

    def test_foreign_malformed_or_preexisting_target_snapshot_is_protected(self):
        evidence = self.run_job()
        self.assert_protected(evidence, 'backup_snapshot_unverified', before=None)
        self.assert_protected(evidence, 'backup_snapshot_unverified', game='enderal')
        self.assert_protected(evidence, 'backup_snapshot_unverified', data_root=self.root / 'other-instance')
        self.assert_protected(evidence, 'backup_snapshot_unverified', before={**evidence['before'], 'profile': 'Other'})
        before = dict(evidence['before'])
        before['mods'] = [*before['mods'], {'name': 'NEW VERSION', 'priority': 99, 'active': False}]
        self.assert_protected(evidence, 'backup_snapshot_unverified', before=snapshot_for_backup(before))
        before = dict(evidence['before'])
        before['recovery_identity'] = None
        self.assert_protected(evidence, 'backup_snapshot_unverified', before=snapshot_for_backup(before))

    def test_plan_must_corroborate_result_and_have_ordinary_archive_identity(self):
        evidence = self.run_job()
        for key, value in (('name', 'Different mod'), ('active', True), ('active', 0), ('priority', True),
                           ('priority', -1), ('expected_sha256', None), ('archive_identity', None)):
            with self.subTest(key=key):
                self.assert_protected(evidence, 'install_plan_unverified', plan={**evidence['plan'], key: value})
        plan = deepcopy(evidence['plan'])
        plan['archive_identity']['file_identity'][4] = '2'
        self.assert_protected(evidence, 'install_plan_unverified', plan=plan)
        plan = deepcopy(evidence['plan'])
        plan['archive'] = plan['archive_identity']['path'] = '..\\outside.zip'
        self.assert_protected(evidence, 'install_plan_unverified', plan=plan)

    def test_self_consistent_snapshot_from_another_profile_does_not_match_the_request(self):
        evidence = self.run_job()
        before = snapshot_for_backup(dict(evidence['before'], profile='Other profile'))
        self.assert_protected(evidence, 'request_identity_unverified', before=before)
        plan = deepcopy(evidence['plan'])
        plan['archive'] = plan['archive_identity']['path'] = str(self.root / 'downloads' / 'different.zip')
        self.assert_protected(evidence, 'request_identity_unverified', plan=plan)

    def test_forward_slash_request_and_uppercase_approved_hash_are_reconstructed(self):
        checksum = digest(self.archive.read_bytes())
        evidence = self.run_job(active=False, archive=self.archive.as_posix(), expected_sha256=checksum.upper())
        self.assertEqual(evidence['plan']['expected_sha256'], checksum)
        self.assertIsNone(retention_protection_reason(**evidence))
