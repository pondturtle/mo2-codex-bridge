"""Verify the recovery decision and the last checks before MO2 changes providers."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import managed_operations as op, operations, recovery_history
from mo2_codex_bridge import staged_recovery as rec
from mo2_codex_bridge.common import digest, snapshot_for_backup, write_json
from mo2_codex_bridge.job_store import public_job
from test_rc6_final_proof import history
from test_rc7_recovery import ck, fixture, rs, stage


def begin(f):
    return ck.StagedUpdateCheckpointTests.start_update(f, activate=True)


def marker(backup):
    return backup / 'staged-update.sha256'


class StageConfirmationTests(TestCase):
    def test_follow_the_actual_recovery_guidance_with_and_without_a_cached_failure(self):
        for cold in (False, True):
            with self.subTest(cold=cold), fixture(rs.StagedResumeTests) as f:
                path, backup, approval = stage(f, cold=cold)
                receipt = json.loads(path.read_bytes())
                reason = 'installed_archive_origin_unverified'
                receipt['outcome']['failure']['reason'] = reason
                write_json(path, receipt)
                cached = public_job(f.store.get(ck.JOB_ID), clock=f.store.clock)
                self.assertEqual(cached['failure'].get('reason'), reason if cold else None)
                row = history(f)
                self.assertEqual(row['blocker'], reason)
                check = row['next_read_only_check']
                self.assertEqual(check, {'action': 'inspect_staged_update', 'params': {'job_id': ck.JOB_ID}})
                current = f.ops.dispatch(check['action'], check['params'])
                self.assertEqual(current['blockers'], [reason])
                self.assertNotIn('resume_token', current)
                with self.assertRaises(ValueError):
                    f.request(approval)
                self.assertFalse((backup / rec.RESUME_CLAIM).exists())

    def test_final_readback_failure_without_either_refusal_record(self):
        # Even if the final file was written, a failed readback cannot leave
        # a resumable stage when neither store could record the refusal.
        from mo2_codex_bridge import job_store
        for restart in (False, True):
            with self.subTest(restart=restart), fixture(rs.StagedResumeTests) as f:
                f.ops.recovery_job = f.store.cached_for_recovery
                original = op.write_json
                failure = operations.write_json
                check = op._record_matches
                finish = f.store.complete
                failures = []

                def save(path, data):
                    if path.name == 'staged-update.json' and data.get('proof_failure') == 'final_stage_check_failed':
                        failures.append('demote')
                        raise OSError('record unavailable')
                    original(path, data)

                def journal(path, data):
                    if path.name == 'error.json':
                        failures.append('error')
                        raise OSError('storage unavailable')
                    failure(path, data)

                def readback(folder, name, raw):
                    if name == 'staged-update.json':
                        self.assertEqual((folder / name).read_bytes(), raw)
                        failures.append('readback')
                        raise OSError('read unavailable')
                    return check(folder, name, raw)

                def complete(job):
                    with patch.object(job_store, 'atomic_write', side_effect=OSError('receipt unavailable')):
                        finish(job)
                    self.assertFalse(job['receipt_recorded'])

                with (patch.object(op, 'write_json', save), patch.object(op, '_record_matches', readback),
                      patch.object(operations, 'write_json', journal), patch.object(f.store, 'complete', complete),
                      self.assertRaisesRegex(OSError, 'read unavailable')):
                    begin(f)
                self.assertEqual(failures, ['readback', 'demote', 'error'])
                self.assertEqual(f.preview()['blockers'], ['checkpoint_invalidation_failed'])
                if restart:
                    f.restart_receipts()
                else:
                    now = f.store.cache[ck.JOB_ID]['finished'] + f.store.mutation_ttl + 1
                    f.store.clock = lambda: now
                    f.store.prune()
                f.ops.recovery_job = f.store.cached_for_recovery
                self.assertNotIn(ck.JOB_ID, f.store.cache)
                self.assertEqual(f.store[ck.JOB_ID]['status'], 'unknown')
                f.archive.unlink()
                current = f.preview()
                self.assertEqual(current['blockers'], ['final_stage_unconfirmed'])
                self.assertEqual(history(f)['blocker'], 'final_stage_unconfirmed')
                self.assertNotIn('resume_token', current)
                self.assertEqual(len(f.install_calls), 1)
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))

    def test_confirmation_is_exact_exclusive_and_required_after_approval(self):
        with fixture(rs.StagedResumeTests) as f:
            approval = f.interrupted_stage()
            backup = f.original_backup
            ack = marker(backup)
            raw = (backup / 'staged-update.json').read_bytes()
            self.assertEqual(ack.read_bytes(), digest(raw).encode('ascii'))
            for changed in (None, b'', b'0' * 64, b'x' * 65):
                with self.subTest(change=changed):
                    if changed is None:
                        ack.unlink()
                    else:
                        ack.write_bytes(changed)
                    self.assertEqual(history(f)['blocker'], 'final_stage_unconfirmed')
                    self.assertEqual(f.preview()['blockers'], ['final_stage_unconfirmed'])
            with self.assertRaises(ValueError):
                f.request(approval)
            self.assertFalse((backup / rec.RESUME_CLAIM).exists())

    def test_existing_marker_is_never_overwritten(self):
        with fixture(rs.StagedResumeTests) as f:
            original = op.write_json

            def intercept(path, data):
                original(path, data)
                if path.name == 'staged-update.json' and data.get('final_proof') is True:
                    marker(path.parent).write_bytes(b'other writer')

            with patch.object(op, 'write_json', intercept), self.assertRaises(FileExistsError):
                begin(f)
            folder = ck.StagedUpdateCheckpointTests.checkpoint_path(f).parent
            self.assertEqual(marker(folder).read_bytes(), b'other writer')
            self.assertFalse(f.ops.is_active('Replacement'))
            self.assertNotIn('resume_token', f.preview())

    def test_confirmed_older_producers_only(self):
        for producer in ('0.5.0-rc.6', '0.5.0-rc.7', '0.5.0-rc.8', '0.5.0', 'unknown'):
            with self.subTest(version=producer), fixture(rs.StagedResumeTests) as f:
                f.interrupted_stage()
                backup = f.original_backup
                before = json.loads((backup / 'before.json').read_bytes())
                before = snapshot_for_backup({**before, 'bridge_version': producer})
                write_json(backup / 'before.json', before)
                path = backup / 'staged-update.json'
                write_json(path, {**json.loads(path.read_bytes()), 'schema': 2, 'before_revision': before['revision']})
                marker(backup).unlink()
                preview = f.preview()
                if producer in ('0.5.0-rc.6', '0.5.0-rc.7'):
                    self.assertTrue(f.request(preview)['update_activated'])
                    self.assertNotIn('resume_token', f.preview())
                else:
                    self.assertEqual(preview['blockers'], ['legacy_stage_origin_unconfirmed'])
                    self.assertEqual(history(f)['blocker'], 'legacy_stage_origin_unconfirmed')

    def test_confirmation_change_after_move_stops_enable(self):
        with fixture(rs.StagedResumeTests) as f:
            approval = f.interrupted_stage()
            move = f.organizer.ml.setPriority

            def change(name, priority):
                value = move(name, priority)
                marker(f.original_backup).unlink()
                return value

            with (patch.object(f.organizer.ml, 'setPriority', change), patch.object(f.organizer.ml, 'setActive') as active,
                  self.assertRaises(ValueError)):
                f.request(approval)
            active.assert_not_called()
            self.assertTrue(f.ops.is_active('B'))
            self.assertNotIn('resume_token', f.preview())

    def test_disabled_update_needs_no_activation_confirmation(self):
        with fixture(rs.StagedResumeTests) as f:
            ck.StagedUpdateCheckpointTests.start_update(f, activate=False)
            path = ck.StagedUpdateCheckpointTests.checkpoint_path(f)
            self.assertFalse(marker(path.parent).exists())
            self.assertEqual(f.preview()['status'], 'staged_only')

    def test_history_confirmation_counts_toward_the_read_limit(self):
        with fixture(rs.StagedResumeTests) as f:
            f.interrupted_stage()
            folder = f.original_backup
            files = [folder / k for k in ('job.json', 'staged-update.json')] * 2
            files += [folder / 'before.json', f.store._file(ck.JOB_ID), marker(folder)]
            cost = sum(path.stat().st_size + 1 for path in files)
            for delta in (-1, 0):
                with patch.object(recovery_history, '_READ_LIMIT', cost + delta):
                    page = f.ops.dispatch('search_recovery_history', {'profile': f.ops.snapshot()['profile']})
                    self.assertEqual(len(page['history']), int(delta == 0))
                    if delta:
                        self.assertEqual(page['coverage']['read_limit_blocked_backup_id'], folder.name)


class HandoffTests(TestCase):
    def test_edit_before_priority_keeps_original_order(self):
        for resume in (False, True):
            with self.subTest(resume=resume), fixture(rs.StagedResumeTests) as f:
                approval = f.interrupted_stage() if resume else None
                original = f.ops.move_mod
                saved = f.root / 'profile/modlist.txt'
                observed = []

                def intervene(*args, **kwargs):
                    observed.append((list(f.organizer.ml.order), saved.read_bytes()))
                    stat = f.payload.stat()
                    f.payload.write_bytes(b'value=BAD\n')
                    os.utime(f.payload, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                    return original(*args, **kwargs)

                with (patch.object(f.ops, 'move_mod', intervene), patch.object(f.organizer.ml, 'setPriority') as move,
                      self.assertRaisesRegex(ValueError, 'changed after it was hashed')):
                    f.request(approval) if resume else begin(f)
                move.assert_not_called()
                self.assertEqual(observed, [(f.organizer.ml.order, saved.read_bytes())])
                self.assertTrue(f.ops.is_active('B'))
                self.assertFalse(f.ops.is_active('Replacement'))

    def test_writer_during_handoff_cannot_move_changed_payload(self):
        for resume in (False, True):
            with self.subTest(resume=resume), fixture(rs.StagedResumeTests) as f, ThreadPoolExecutor(1) as pool:
                approval = f.interrupted_stage() if resume else None
                check = op._Change.require_plugin_save
                events = []

                def intervene(change, *args, **kwargs):
                    check(change, *args, **kwargs)
                    if change.progress['stage'] == 'set-new-mod-priority':
                        with self.assertRaises(PermissionError):
                            pool.submit(f.payload.write_bytes, b'value=BAD\n').result(timeout=10)
                        events.append('denied')

                with patch.object(op._Change, 'require_plugin_save', intervene):
                    result = f.request(approval) if resume else begin(f)
                self.assertEqual(events, ['denied'])
                self.assertTrue(result['update_activated'])
                self.assertEqual(f.payload.read_bytes(), b'value=new\n')
                f.payload.write_bytes(b'released')

    def test_late_revocation_prevents_each_next_setter(self):
        for resume in (False, True):
            for target, moves, activations in (('set-new-mod-priority', 0, 0),
                                               ('activate-updated-version-beside-previous', 1, 0),
                                               ('disable-previous-version', 1, 1)):
                with self.subTest(resume=resume, stage=target), fixture(rs.StagedResumeTests) as f:
                    approval = f.interrupted_stage() if resume else None
                    check = op._Change.require_plugin_save
                    ml = f.organizer.ml

                    def revoked():
                        raise RuntimeError('Permission revoked')

                    def intervene(change, *args, **kw):
                        check(change, *args, **kw)
                        if change.progress['stage'] == target:
                            change.ops.write_policy_guard = revoked

                    with (patch.object(op._Change, 'require_plugin_save', intervene),
                          patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
                          patch.object(ml, 'setActive', wraps=ml.setActive) as active,
                          self.assertRaisesRegex(RuntimeError, 'Permission revoked')):
                        f.request(approval) if resume else begin(f)
                    self.assertEqual((move.call_count, active.call_count), (moves, activations))
                    self.assertTrue(f.ops.is_active('B'))
                    self.assertEqual(f.ops.is_active('Replacement'), activations == 1)
