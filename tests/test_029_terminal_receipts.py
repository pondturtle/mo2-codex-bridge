"""Large mutation outcomes remain terminal even after the job cache is gone."""

import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import job_store, operations
from mo2_codex_bridge.common import write_json
from mo2_codex_bridge.job_store import JobStore, public_job
import test_bridge


BACKUP_ID = '20261205-123456-abc12345'


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def order_digest(order):
    return sha256(json.dumps(order, ensure_ascii=False, separators=(',', ':')).encode('utf-8'))


class TerminalReceiptTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def running(self, store, action, params=None, *, job_id='receipt-test'):
        job = {'job_id': job_id, 'action': action, 'params': params or {}, 'status': 'running'}
        store.reserve(job, mutation=True)
        return job

    def link(self, store, job):
        folder = self.ops.data / 'backups' / BACKUP_ID
        folder.mkdir(parents=True)
        store.link_backup(job, folder)
        return folder

    def test_dispatched_1402_plugin_order_survives_restart_and_cache_eviction(self):
        store = JobStore(self.ops.data, mutation_limit=1)
        plugins = self.organizer.pl
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda *args: '2.5.2')
        others = [f'Fixture-{index:04d}-{("x" * 47)}-é.esp' for index in range(1400)]
        plugins.order.extend(others)
        plugins.refresh_indexes()
        plugins.write_files()
        (self.root / 'profile/lockedorder.txt').write_text('# no locks\n', encoding='utf-8')
        snapshot = self.ops.snapshot()
        requested = ['Master.esm', 'Child.esp', *reversed(others)]
        params = {'plugins': requested, 'expected_profile': 'Test', 'expected_revision': snapshot['revision']}
        job = self.running(store, 'set_plugin_order', params)
        self.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
        with (patch.object(operations, 'live_locks_present', create=True, return_value=False),
              patch.object(plugins, 'setLoadOrder', wraps=plugins.setLoadOrder) as setter):
            result = self.ops.dispatch(job['action'], params)
            job.update(status='done', result=result)
            self.assertGreater(len(json.dumps(result, ensure_ascii=False).encode('utf-8')), job_store.RECEIPT_BYTES)
            store.complete(job)
            self.assertTrue(job['receipt_recorded'])
            self.assertEqual(public_job(store[job['job_id']])['result'], result)
            saved_folder = self.ops.data / 'backups' / result['backup_id']
            saved = (saved_folder / 'result.json').read_bytes()
            self.assertEqual(json.loads(saved)['result'], result)

            # A second receipt evicts the original full in-memory response.
            newer = self.running(store, 'set_mod_active', job_id='later-mutation')
            newer.update(status='done', result={'active': True})
            store.complete(newer)
            self.assertNotIn(job['job_id'], store.cache)
            reopened = JobStore(self.ops.data)
            replay = reopened.lookup(job['job_id'], job['action'], params)
            self.assertEqual(replay['status'], 'done')
            self.assertEqual(replay, store.lookup(job['job_id'], job['action'], params))
            self.assertNotIn('recovery_required', replay)
            self.assertTrue(replay['receipt_compacted'])
            summary = replay['result']
            self.assertTrue(summary['receipt_compacted'])
            self.assertTrue(summary['exact_match'])
            self.assertTrue(summary['persisted'])
            self.assertEqual(summary['verified_files'], ['loadorder.txt', 'plugins.txt'])
            self.assertEqual(summary['requested_count'], 1402)
            self.assertEqual(summary['actual_count'], 1402)
            self.assertEqual(summary['requested_order_sha256'], order_digest(requested))
            self.assertEqual(summary['actual_order_sha256'], order_digest(requested))
            self.assertEqual(replay['backup_id'], result['backup_id'])
            self.assertEqual(summary['backup_id'], result['backup_id'])
            self.assertEqual(summary['receipt_details'], {'backup_id': result['backup_id'], 'file': 'result.json'})
            self.assertEqual(summary['receipt_details_sha256'], sha256(saved))
            self.assertNotIn('actual', summary)
            self.assertNotIn('requested', summary)
            self.assertLess(reopened._file(job['job_id']).stat().st_size, 1500)
            with self.assertRaisesRegex(ValueError, 'already reserved'):
                reopened.reserve(dict(job), mutation=True)
            with self.assertRaisesRegex(ValueError, 'another operation'):
                reopened.lookup(job['job_id'], job['action'], {**params, 'plugins': others})
            setter.assert_called_once_with(requested)
        self.assertEqual(plugins.order, requested)

    def test_exact_byte_threshold_keeps_full_receipt_then_compacts_one_byte_over(self):
        store = JobStore(self.ops.data)
        for trial, offset in enumerate((0, -1)):
            with self.subTest(offset=offset):
                job = self.running(store, 'set_mod_active', job_id=f'threshold-{trial}')
                result = {'active': False, 'large_detail': 'š' * 650}
                job.update(status='done', result=result)
                prior = store._read(job['job_id'])
                full = dict(prior, state='terminal', outcome=public_job(job))
                size = len(json.dumps(full, ensure_ascii=False, sort_keys=True).encode('utf-8'))
                with patch.object(job_store, 'RECEIPT_BYTES', size + offset):
                    store.complete(job)
                    self.assertLessEqual(store._file(job['job_id']).stat().st_size, size + offset)
                    receipt = JobStore(self.ops.data)[job['job_id']]
                self.assertEqual(receipt['status'], 'done')
                if offset:
                    self.assertTrue(receipt['receipt_compacted'])
                    self.assertTrue(receipt['result']['receipt_details_unavailable'])
                    self.assertFalse(receipt['result']['active'])
                    self.assertNotIn('large_detail', receipt['result'])
                else:
                    self.assertEqual(receipt['result'], result)

    def test_mismatching_result_journal_cannot_be_advertised_as_verified_details(self):
        store = JobStore(self.ops.data)
        job = self.running(store, 'set_plugin_order')
        folder = self.link(store, job)
        order = ['Alpha.esp', 'Beta.esp']
        result = {'backup_id': folder.name, 'requested': order, 'actual': order, 'exact_match': True,
                  'persisted': True, 'padding': 'x' * 1600}
        write_json(folder / 'result.json', {'action': job['action'], 'result': {**result, 'actual': order[::-1]}})
        job.update(status='done', result=result)
        with patch.object(job_store, 'RECEIPT_BYTES', 1500):
            store.complete(job)
        receipt = JobStore(self.ops.data)[job['job_id']]
        self.assertEqual(receipt['status'], 'done')
        self.assertEqual(receipt['backup_id'], folder.name)
        self.assertTrue(receipt['result']['receipt_details_unavailable'])
        self.assertNotIn('receipt_details', receipt['result'])
        self.assertEqual(receipt['result']['actual_order_sha256'], order_digest(order))

    def test_oversized_failure_keeps_known_no_change_and_verifies_error_journal(self):
        store = JobStore(self.ops.data)
        job = self.running(store, 'resume_staged_update')
        folder = self.link(store, job)
        failure = {'backup_id': folder.name, 'phase': 'preflight', 'error_type': 'ValueError',
                   'reason': 'fixture_refusal', 'message': 'š' * 1600, 'changes_may_have_occurred': False,
                   'recovery_details': {'original_job_id': 'original-job', 'original_backup_id': '20261205-120000-abc12345',
                                        'resume_job_id': job['job_id'], 'resume_backup_id': folder.name}}
        path = folder / 'error.json'
        write_json(path, failure)
        job.update(status='failed', failure={**failure, 'error_recorded': True, 'pending': False, 'job_id': job['job_id']})
        with patch.object(job_store, 'RECEIPT_BYTES', 1500):
            store.complete(job)
        receipt = JobStore(self.ops.data)[job['job_id']]
        self.assertEqual(receipt['status'], 'failed')
        self.assertNotIn('recovery_required', receipt)
        summary = receipt['failure']
        self.assertEqual(summary['phase'], 'preflight')
        self.assertEqual(summary['reason'], 'fixture_refusal')
        self.assertFalse(summary['changes_may_have_occurred'])
        self.assertEqual(summary['recovery_details'], failure['recovery_details'])
        self.assertEqual(summary['receipt_details'], {'backup_id': folder.name, 'file': 'error.json'})
        self.assertEqual(summary['receipt_details_sha256'], sha256(path.read_bytes()))

    def test_failure_after_completed_write_retains_compact_completed_result(self):
        store = JobStore(self.ops.data)
        job = self.running(store, 'set_plugin_order')
        folder = self.link(store, job)
        order = ['Alpha.esp']
        completed = {'backup_id': folder.name, 'persisted': True, 'exact_match': True,
                     'requested': order, 'actual': order, 'large_detail': 'x' * 1800}
        failure = {'backup_id': folder.name, 'phase': 'result_record', 'completed_result': completed,
                   'error_recorded': False, 'changes_may_have_occurred': True}
        job.update(status='failed', failure=failure)
        with patch.object(job_store, 'RECEIPT_BYTES', 1500):
            store.complete(job)
        receipt = JobStore(self.ops.data)[job['job_id']]
        self.assertEqual(receipt['status'], 'failed')
        self.assertTrue(receipt['failure']['changes_may_have_occurred'])
        self.assertTrue(receipt['failure']['receipt_details_unavailable'])
        summary = receipt['failure']['completed_result']
        self.assertTrue(summary['exact_match'])
        self.assertTrue(summary['persisted'])
        self.assertEqual(summary['actual_order_sha256'], order_digest(order))

    def test_interrupted_and_legacy_size_limited_claims_remain_recovery_required(self):
        store = JobStore(self.ops.data)
        job = self.running(store, 'set_plugin_order')
        folder = self.link(store, job)
        for legacy_recovery in (False, True):
            with self.subTest(legacy_recovery=legacy_recovery):
                if legacy_recovery:
                    prior = store._read(job['job_id'])
                    prior['recovery'] = {'message': 'Legacy receipt kept only its claim', 'backup_id': folder.name}
                    write_json(store._file(job['job_id']), prior)
                reopened = JobStore(self.ops.data)
                receipt = reopened[job['job_id']]
                self.assertEqual(receipt['status'], 'unknown')
                self.assertTrue(receipt['recovery_required'])
                self.assertTrue(receipt['pending'])
                self.assertEqual(receipt['backup_id'], folder.name)
                with self.assertRaisesRegex(ValueError, 'already reserved'):
                    reopened.reserve(dict(job), mutation=True)
