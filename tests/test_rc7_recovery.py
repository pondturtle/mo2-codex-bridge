"""Exercise the real receipt store, not just a patched status callback."""
from contextlib import ExitStack
import json
import mmap
import os
from pathlib import Path
import tempfile
from unittest import TestCase
from unittest.mock import patch

import test_staged_update_resume as rs
import test_staged_update_checkpoint as ck
from test_rc8_stage_identity import fixture
from mo2_codex_bridge import managed_operations as op, staged_recovery as rec, staged_resume as resume


def stage(f, *, interrupted=False, cold=False):
    error = ck.AbruptExit if interrupted else ValueError('Interrupted planning')
    with patch.object(op, '_plan_update_activation', side_effect=error), f.assertRaises(
            ck.AbruptExit if interrupted else ValueError):
        ck.StagedUpdateCheckpointTests.start_update(f, activate=True)
    file = f.store._file(ck.JOB_ID)
    receipt = json.loads(file.read_bytes())
    f.assertEqual(receipt['state'], 'claimed' if interrupted else 'terminal')
    if cold or interrupted:
        f.restart_receipts()
    f.ops.recovery_job = f.store.cached_for_recovery
    f.archive.unlink()
    approval = f.preview()
    f.assertIn('resume_token', approval)
    return file, f.ops.data / 'backups' / receipt['backup_id'], approval


class DurableRecovery(TestCase):
    def test_locked_checkpoint_and_terminal_receipt_leave_a_durable_veto(self):
        if os.name != 'nt':
            self.skipTest('Windows sharing modes')
        from mo2_codex_bridge.nexus_file_identity import open_windows_file
        from test_rc6_final_proof import history

        for restart in (False, True):
            with self.subTest(restart=restart), fixture(rs.StagedResumeTests) as f:
                f.ops.recovery_job = f.store.cached_for_recovery
                original = op.write_json
                receipt = f.store._file(ck.JOB_ID)
                with ExitStack() as locks:
                    def persist(path, value):
                        original(path, value)
                        if Path(path).name == 'staged-update.json' and value.get('final_proof') is True:
                            # Block readback, replacement and the terminal write,
                            # without simulating any of the resulting exceptions.
                            for file, share in ((path, 0), (receipt, 1)):
                                fd = open_windows_file(file, access=0x80000000, sharing=share)
                                locks.callback(os.close, fd)

                    with patch.object(op, 'write_json', persist), self.assertRaises(PermissionError) as err:
                        ck.StagedUpdateCheckpointTests.start_update(f, activate=True)
                    self.assertEqual(err.exception.winerror, 32)
                checkpoint = ck.StagedUpdateCheckpointTests.checkpoint_path(f)
                self.assertIs(json.loads(checkpoint.read_bytes())['final_proof'], True)
                self.assertEqual(json.loads(receipt.read_bytes())['state'], 'claimed')
                error = json.loads((checkpoint.parent / 'error.json').read_bytes())
                self.assertIs(error['recovery_details']['checkpoint_invalidation_failed'], True)
                reason = 'checkpoint_invalidation_failed'
                self.assertEqual(f.preview()['blockers'], [reason])
                if restart:
                    f.restart_receipts()
                    f.ops.recovery_job = f.store.cached_for_recovery
                else:
                    now = f.store.cache[ck.JOB_ID]['finished'] + f.store.mutation_ttl + 1
                    f.store.clock = lambda: now
                    f.store.prune()
                self.assertNotIn(ck.JOB_ID, f.store.cache)
                f.archive.unlink()
                view = f.preview()
                self.assertEqual(view['blockers'], [reason])
                self.assertNotIn('resume_token', view)
                self.assertEqual(history(f)['blocker'], reason)
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))
                self.assertEqual(len(f.install_calls), 1)

    def test_terminal_changes_after_approval_refuse_before_claim(self):
        for kind in ('origin', 'flag', 'truncated', 'missing', 'fingerprint', 'cache', 'error', 'wrong-link'):
            with self.subTest(kind=kind), fixture(rs.StagedResumeTests) as f:
                path, backup, approval = stage(f)
                receipt = json.loads(path.read_bytes())
                failure = receipt['outcome']['failure']
                if kind == 'missing':
                    path.unlink()
                elif kind == 'truncated':
                    path.write_bytes(b'{')
                elif kind == 'cache':
                    f.store[ck.JOB_ID]['failure']['checkpoint_invalidation_failed'] = True
                elif kind == 'error':
                    (backup / 'error.json').unlink()
                else:
                    if kind == 'origin':
                        failure['reason'] = 'installed_archive_origin_unverified'
                    elif kind == 'flag':
                        failure['recovery_details']['checkpoint_invalidation_failed'] = True
                    elif kind == 'fingerprint':
                        receipt['fingerprint'] = '0' * 64
                    else:
                        receipt['backup_id'] = '20000101-000000-00000000'
                    path.write_bytes(json.dumps(receipt).encode())
                self.assertNotIn('resume_token', f.preview())
                with self.assertRaises(ValueError):
                    f.request(approval)
                self.assertFalse((backup / rec.RESUME_CLAIM).exists())
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))
                self.assertEqual(len(f.install_calls), 1)

    def test_error_journal_only_veto_or_broken_record_after_restart(self):
        for kind in ('flag', 'reason', 'wrong-job', 'wrong-action', 'wrong-backup', 'duplicate', 'invalid'):
            with self.subTest(kind=kind), fixture(rs.StagedResumeTests) as f:
                _, backup, approval = stage(f, interrupted=True)
                error = {'action': 'update_archive', 'backup_id': backup.name}
                if kind == 'flag':
                    error['recovery_details'] = {'checkpoint_invalidation_failed': True}
                elif kind == 'reason':
                    error['reason'] = 'installed_archive_origin_unverified'
                elif kind == 'wrong-job':
                    error['job_id'] = 'wrong'
                elif kind == 'wrong-action':
                    error['action'] = 'install_archive'
                elif kind == 'wrong-backup':
                    error['backup_id'] = '20000101-000000-00000000'
                raw = json.dumps(error).encode()
                if kind == 'duplicate':
                    raw = raw[:-1] + b', "action": "update_archive"}'
                (backup / 'error.json').write_bytes(b'{' if kind == 'invalid' else raw)
                self.assertNotIn('resume_token', f.preview())
                with self.assertRaises(ValueError):
                    f.request(approval)
                self.assertFalse((backup / rec.RESUME_CLAIM).exists())

    def test_late_change_stops_next_setter_and_records_actual_providers(self):
        for step in ('move', 'enable', 'disable'):
            for target in ('before.json', 'job.json', rec.RESUME_JOURNAL, 'error.json'):
                with self.subTest(step=step, target=target), fixture(rs.StagedResumeTests) as f:
                    _, backup, approval = stage(f, interrupted=step == 'enable', cold=step == 'disable')
                    ml, calls, edited = f.organizer.ml, [], {}
                    priority, active = ml.setPriority, ml.setActive

                    def after(label, result):
                        calls.append(label)
                        if label == step:
                            path = backup / target
                            if target == rec.RESUME_JOURNAL:
                                path, = backup.parent.glob('*/' + rec.RESUME_JOURNAL)
                            value = json.loads(path.read_bytes()) if path.exists() else {}
                            value['profile' if target == 'before.json' else 'job_id'] = 'changed'
                            edited[path] = json.dumps(value).encode()
                            path.write_bytes(edited[path])
                        return result

                    with (patch.object(ml, 'setPriority', lambda *args: after('move', priority(*args))),
                          patch.object(ml, 'setActive', lambda name, on: after(
                              'enable' if on else 'disable', active(name, on))),
                          self.assertRaises((ValueError, OSError)) as failure):
                        f.request(approval)
                    order = ['move', 'enable', 'disable']
                    self.assertEqual(calls, order[:order.index(step) + 1])
                    details = failure.exception.bridge_failure
                    self.assertIs(details['changes_may_have_occurred'], True)
                    states = details['recovery_details']['observed_activation']
                    for role, name, expected in (('original', 'B', step != 'disable'),
                                                 ('replacement', 'Replacement', step != 'move')):
                        self.assertEqual(states[role], {'name': name, 'active': expected})
                        self.assertIs(f.ops.is_active(name), expected)
                    self.assertEqual(len(edited), 1)
                    for path, raw in edited.items():
                        self.assertEqual(path.read_bytes(), raw)
                    f.restart_receipts()
                    f.ops.recovery_job = f.store.cached_for_recovery
                    self.assertNotIn('resume_token', f.preview())
                    self.assertEqual(len(f.install_calls), 1)

    def test_preserve_journal_changed_after_temp_flush(self):
        with fixture(rs.StagedResumeTests) as f:
            _, backup, approval = stage(f)
            original = resume.atomic_write
            changed = b'{"external":true}'

            def write(path, data, **options):
                if json.loads(data)['phase'] == 'completed':
                    prior = options['before_replace']

                    def intervene():
                        path.write_bytes(changed)
                        prior()

                    options['before_replace'] = intervene
                original(path, data, **options)

            with patch.object(resume, 'atomic_write', write), self.assertRaises(OSError):
                f.request(approval)
            journal, = backup.parent.glob('*/' + rec.RESUME_JOURNAL)
            self.assertEqual(journal.read_bytes(), changed)
            self.assertTrue(f.ops.is_active('Replacement'))
            self.assertFalse(f.ops.is_active('B'))
            self.assertNotIn('resume_token', f.preview())

    def test_reloaded_clean_claim_and_failed_plan_can_each_resume_only_once(self):
        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted), fixture(rs.StagedResumeTests) as f:
                _, _, approval = stage(f, interrupted=interrupted, cold=True)
                self.assertTrue(f.request(approval)['update_activated'])
                f.restart_receipts()
                f.ops.recovery_job = f.store.cached_for_recovery
                self.assertEqual(f.preview()['status'], 'completed')
                with self.assertRaises(ValueError):
                    f.request(approval, request_id='second-request')
                self.assertEqual(len(f.install_calls), 1)


class SnapshotChecks(TestCase):
    def test_large_proof_rejects_mapped_writer_or_changed_bytes_and_releases(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'before.json'
            data = b'a' * 160000
            path.write_bytes(data)
            with path.open('r+b') as handle:
                mapping = mmap.mmap(handle.fileno(), 0, access=mmap.ACCESS_WRITE)
            with mapping, ExitStack() as held:
                try:
                    check = rec._before_check(path.parent, data, held)
                except PermissionError:
                    self.assertEqual(os.name, 'nt')
                else:
                    mapping[0] = 98
                    mapping.flush()
                    self.assertFalse(check())
            path.write_bytes(data)
            with ExitStack() as held:
                check = rec._before_check(path.parent, data, held)
                self.assertTrue(check())
                try:
                    path.write_bytes(b'b' + data[1:])
                except PermissionError:
                    self.assertEqual(os.name, 'nt')
                else:
                    self.assertFalse(check())
            path.write_bytes(b'released')

    def test_missing_native_evidence_always_falls_back_to_full_bytes(self):
        for reason in ('volume', 'sequence'):
            with tempfile.TemporaryDirectory() as d, ExitStack() as held:
                path = Path(d) / 'before.json'
                data = b'a' * 160000
                path.write_bytes(data)
                with (patch.object(rec, 'supports_archive_hash_reuse', return_value=reason != 'volume'),
                      patch.object(rec, 'content_signature', return_value=['id', None])):
                    check = rec._before_check(path.parent, data, held)
                    self.assertTrue(check())
                    path.write_bytes(data[:-1] + b'b')
                    self.assertFalse(check())
