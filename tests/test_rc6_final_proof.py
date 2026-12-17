"""A saved payload hash cannot by itself authorize a replacement after a restart."""
import json
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import job_store, managed_operations as op, staged_recovery as recovery, staged_resume
from test_rc8_stage_identity import fixture
import test_staged_update_resume as rs
import test_staged_update_checkpoint as ck


def history(f):
    page = f.ops.dispatch('search_recovery_history', {'profile': f.ops.snapshot()['profile']})
    return next(row for row in page['history'] if row['job_id'] == ck.JOB_ID)


class FinalProofTests(TestCase):
    def assert_disabled(self, f):
        self.assertTrue(f.ops.is_active('B'))
        self.assertFalse(f.ops.is_active('Replacement'))
        self.assertEqual(len(f.install_calls), 1)

    def assert_blocked(self, f, reason):
        result = f.preview()
        self.assertNotIn('resume_token', result)
        self.assertFalse(result['eligible_for_resume_review'])
        self.assertIn(reason, result['blockers'])
        row = history(f)
        self.assertEqual(row['disposition'], 'manual_review')
        self.assertEqual(row['blocker'], reason)
        self.assertEqual(row['next_read_only_check'], {'action': 'inspect_staged_update', 'params': {'job_id': ck.JOB_ID}})
        self.assert_disabled(f)

    def test_conflict_after_first_checkpoint_survives_double_persistence_failure(self):
        for mode in ('ordinary', 'compact', 'lost'):
            with self.subTest(mode=mode), fixture(rs.StagedResumeTests) as f:
                side = f.archive.with_suffix('.zip.meta')
                origin = b'[General]\nmodID=12\nfileID=34\n'
                side.write_bytes(origin)

                def add_ids(name):
                    meta = f.root / 'mods' / name / 'meta.ini'
                    meta.write_bytes(meta.read_bytes() + b'[installedFiles]\nsize=1\n1\\modid=12\n1\\fileid=34\n')

                f.install_hook = add_ids
                save, finish = op.write_json, f.store.complete
                failures = []

                def persist(path, value):
                    if Path(path).name == 'staged-update.json':
                        if value.get('proof_failure') == 'final_stage_check_failed':
                            failures.append('invalidation')
                            raise OSError('fixture refused superseding checkpoint')
                        if value['phase'] == 'verified':
                            self.assertNotIn('final_proof', value)
                            save(path, value)
                            side.write_bytes(origin.replace(b'34', b'35'))
                            return
                    save(path, value)

                def complete(job):
                    if mode == 'lost':
                        with patch.object(job_store, 'atomic_write', side_effect=OSError('receipt unavailable')):
                            finish(job)
                        self.assertFalse(job['receipt_recorded'])
                        return
                    if mode == 'compact':
                        job['failure']['padding'] = 'x' * (job_store.RECEIPT_BYTES + 1)
                    finish(job)

                with (patch.object(op, 'write_json', side_effect=persist),
                      patch.object(f.store, 'complete', side_effect=complete),
                      self.assertRaises(RuntimeError) as raised):
                    ck.StagedUpdateCheckpointTests.start_update(f, activate=True)
                self.assertEqual(raised.exception.bridge_failure['reason'], 'installed_archive_origin_unverified')
                self.assertEqual(failures, ['invalidation'])
                side.write_bytes(origin)  # matching metadata later must not erase the refusal
                for _ in range(2):
                    f.restart_receipts()
                    job = f.store[ck.JOB_ID]
                    if mode == 'lost':
                        self.assertEqual(job['status'], 'unknown')
                        self.assert_blocked(f, 'final_stage_unconfirmed')
                    else:
                        self.assertEqual(bool(job.get('receipt_compacted')), mode == 'compact')
                        self.assertIs(job['failure']['recovery_details']['checkpoint_invalidation_failed'], True)
                        self.assert_blocked(f, 'installed_archive_origin_unverified')

    def test_failed_or_silent_proof_promotion_never_reaches_activation(self):
        for mode in ('failed', 'silent'):
            with self.subTest(mode=mode), fixture(rs.StagedResumeTests) as f:
                save = op.write_json
                seen = []

                def persist(path, data):
                    if Path(path).name == 'staged-update.json' and data.get('final_proof') is True:
                        seen.append(data['phase'])
                        if mode == 'failed':
                            raise OSError('promotion unavailable')
                        return
                    save(path, data)

                with (patch.object(op, 'write_json', side_effect=persist),
                      patch.object(op, '_plan_update_activation') as activate, self.assertRaises(OSError)):
                    ck.StagedUpdateCheckpointTests.start_update(f, activate=True)
                self.assertEqual(seen, ['verified'])
                activate.assert_not_called()
                f.restart_receipts()
                self.assertNotIn('resume_token', f.preview())
                self.assert_disabled(f)

    def test_final_proof_is_literal_and_cannot_be_downgraded(self):
        with fixture(rs.StagedResumeTests) as f:
            approval = f.interrupted_stage()
            path = f.original_backup / 'staged-update.json'
            record = json.loads(path.read_bytes())
            self.assertIs(record.pop('final_proof'), True)
            self.assertIn('resume_token', approval)
            for value in (False, None, 'true', 1, [], {}):
                with self.subTest(value=value):
                    op.write_json(path, {**record, 'final_proof': value})
                    self.assert_blocked(f, 'final_stage_unconfirmed')
            op.write_json(path, {**record, 'schema': 1})
            self.assert_blocked(f, 'legacy_stage_origin_unconfirmed')
            with patch.object(staged_resume, '_claim_stage') as claim, self.assertRaises(ValueError):
                f.request(approval)
            claim.assert_not_called()
            self.assert_disabled(f)

    def test_only_known_older_producers_can_use_a_legacy_activation_record(self):
        doc = dict(phase='verified', schema=1, activate_update=True)
        for version in ('0.3.0', '0.4.0', '0.5.0-rc.3'):
            self.assertIsNone(recovery._staging_blocker({}, doc, {'bridge_version': version}))
        for version in ('0.5.0-rc.4', '0.5.0-rc.5', '0.5.0-rc.6', '', None, 1, '0.5.0'):
            self.assertEqual(recovery._staging_blocker({}, doc, {'bridge_version': version}),
                             'legacy_stage_origin_unconfirmed')

    def test_negative_or_malformed_receipt_trumps_prior_approval_and_positive_proof(self):
        for record, reason in (({'failure': {'checkpoint_invalidation_failed': True}}, 'checkpoint_invalidation_failed'),
                               ({'recovery_details': {'checkpoint_invalidation_failed': 1}}, 'checkpoint_invalidation_failed'),
                               ({'reason': 'installed_archive_origin_unverified'}, 'installed_archive_origin_unverified'),
                               ({'failure': {'reason': []}}, 'job_receipt_unreadable'),
                               ({'failure': {'recovery_details': None}}, 'job_receipt_unreadable'),
                               ({'status': 'failed'}, 'job_receipt_unreadable')):
            with self.subTest(record=record), fixture(rs.StagedResumeTests) as f:
                approval = f.interrupted_stage()
                lookup = f.ops.recovery_job
                f.ops.recovery_job = lambda key: {**lookup(key), **record} if key == ck.JOB_ID else lookup(key)
                self.assert_blocked(f, reason)
                with patch.object(staged_resume, '_claim_stage') as claim, self.assertRaises(ValueError):
                    f.request(approval)
                claim.assert_not_called()
                self.assert_disabled(f)

    def test_refusal_during_last_policy_check_stops_native_setters(self):
        for source in ('receipt', 'journal'):
            with self.subTest(source=source), fixture(rs.StagedResumeTests) as f:
                approval = f.interrupted_stage()
                check = op._Change.require_plugin_save
                path = f.original_backup / 'staged-update.json'
                lookup = f.ops.recovery_job
                seen = []

                def after_save(change, *args, **kwargs):
                    result = check(change, *args, **kwargs)
                    if change.progress['stage'] == 'set-new-mod-priority':
                        seen.append(source)
                        if source == 'receipt':
                            def refuse(key):
                                return ({**lookup(key), 'checkpoint_invalidation_failed': True}
                                        if key == ck.JOB_ID else lookup(key))
                            f.ops.recovery_job = refuse
                        else:
                            op.write_json(path, {**json.loads(path.read_bytes()), 'final_proof': False})
                    return result

                with (patch.object(op._Change, 'require_plugin_save', after_save),
                      patch.object(f.organizer.ml, 'setPriority') as move,
                      patch.object(f.organizer.ml, 'setActive') as enable,
                      self.assertRaises(ValueError)):
                    f.request(approval)
                self.assertEqual(seen, [source])
                move.assert_not_called()
                enable.assert_not_called()
                self.assert_disabled(f)
