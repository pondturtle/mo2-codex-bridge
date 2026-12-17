"""Resume only the exact durable stage, with native state and single-use evidence."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from zipfile import ZipFile

from mo2_codex_bridge import managed_operations, staged_resume
from mo2_codex_bridge.common import digest
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.nexus_archive import _root
from mo2_codex_bridge.staged_payload import verify_staged_payload
from mo2_codex_bridge.staged_recovery import RESUME_ACTION, RESUME_CLAIM, RESUME_JOURNAL
import test_operation_fixes as fixtures
import test_staged_update_checkpoint as checkpoints


class StagedResumeTests(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.payload = self.root / 'mods/Replacement/options.ini'
        self.make_plain_archive()

    def make_plain_archive(self, *, plugin=None):
        with ZipFile(self.archive, 'w') as archive:
            archive.writestr('options.ini', b'value=new\n')
            if plugin is not None:
                archive.writestr(plugin, fixtures.plugin_bytes())

    def interrupted_stage(self):
        with (patch.object(managed_operations, '_plan_update_activation', side_effect=checkpoints.AbruptExit),
              self.assertRaises(checkpoints.AbruptExit)):
            checkpoints.StagedUpdateCheckpointTests.start_update(self, activate=True)
        self.restart_receipts()
        self.assertEqual(self.store[checkpoints.JOB_ID]['status'], 'unknown')
        self.original_backup = self.ops.data / 'backups' / self.store[checkpoints.JOB_ID]['backup_id']
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        return self.preview()

    def restart_receipts(self):
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get

    def preview(self):
        return self.ops.dispatch('inspect_staged_update', {'job_id': checkpoints.JOB_ID})

    def request(self, preview, *, request_id='resume-first', **overrides):
        fields = ('job_id', 'resume_token', 'expected_profile', 'expected_revision')
        params = {key: preview[key] for key in fields} | overrides
        job = {'job_id': request_id, 'action': RESUME_ACTION, 'status': 'running', 'params': params}
        self.store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda folder: self.store.link_backup(job, folder)
        try:
            result = self.ops.dispatch(RESUME_ACTION, params)
        except Exception as error:
            job.update(status='failed', failure=error.bridge_failure)
            self.store.complete(job)
            raise
        job.update(status='done', result=result)
        self.store.complete(job)
        return result

    def assert_no_activation(self, before):
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(len(self.install_calls), 1)

    def test_exact_stage_resumes_without_source_archive_or_another_install(self):
        self.registry['B'] = {'Update.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.new_specs = self.registry['B']
        self.refresh()
        self.organizer.pl.active.remove('Update.esp')
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        baseline = self.ops.snapshot()
        self.make_plain_archive(plugin='Update.esp')
        preview = self.interrupted_stage()
        self.assertEqual(preview['status'], 'verified_stage')
        self.assertIn('resume_token', preview)
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.archive.unlink()

        with (patch.object(self.organizer, 'installMod') as install,
              patch.object(self.organizer.ml, 'removeMod') as remove):
            receipt = self.request(preview)
        install.assert_not_called()
        remove.assert_not_called()
        self.assertTrue(receipt['update_activated'])
        self.assertTrue(receipt['resumed'])
        self.assertEqual(receipt['original_job_id'], checkpoints.JOB_ID)
        self.assertEqual(receipt['original_backup_id'], self.original_backup.name)
        self.assertEqual(receipt['resume_job_id'], 'resume-first')
        self.assertNotEqual(receipt['backup_id'], receipt['original_backup_id'])
        self.assertEqual(receipt['payload_sha256'], preview['payload_sha256'])
        self.assertEqual(set(receipt['verified_files']), {'modlist.txt', 'plugins.txt', 'loadorder.txt'})
        self.assertFalse(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertTrue((self.root / 'mods/B/Update.esp').exists())
        self.assertTrue((self.root / 'mods/Replacement/Update.esp').exists())
        self.assertEqual(self.organizer.pl.origin('Update.esp'), 'Replacement')
        self.assertNotIn('Update.esp', self.organizer.pl.active)
        self.assertEqual(self.organizer.ml.priority('Replacement'), baseline['mods'][1]['priority'])
        self.assertEqual(self.organizer.pl.order, [plugin['name'] for plugin in baseline['plugins']])
        claim = json.loads((self.original_backup / RESUME_CLAIM).read_bytes())
        record = self.ops.data / 'backups' / receipt['backup_id'] / RESUME_JOURNAL
        self.assertEqual(json.loads(record.read_bytes()), {**claim, 'phase': 'completed'})
        self.restart_receipts()
        result = self.preview()
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['resume_job_id'], receipt['resume_job_id'])
        self.assertNotIn('resume_token', result)

    def test_bad_approval_never_reaches_payload_worker_or_claim(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        token = preview['resume_token']
        tampered = token[:-1] + ('1' if token[-1] == '0' else '0')
        for job, override in (
                ('resume-altered', {'resume_token': tampered}),
                ('resume-other-profile', {'expected_profile': 'Other'}),
                ('resume-other-revision', {'expected_revision': 'a' * 64}),
                ('resume-bad-id', {'job_id': '../other'})):
            with (self.subTest(job=job), patch.object(self.ops.archive_verifier, 'run') as worker,
                  self.assertRaises(ValueError) as refusal):
                self.request(preview, request_id=job, **override)
            worker.assert_not_called()
            self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
            self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_no_activation(before)

    def test_restart_expiry_and_checkpoint_change_invalidate_existing_token(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        expiry = int(preview['resume_token'].split('.')[1])
        with (patch.object(staged_resume, 'monotonic_ns', return_value=expiry),
              self.assertRaisesRegex(ValueError, 'expired')):
            self.request(preview, request_id='resume-expired')
        with (patch.object(self.ops, 'resume_token_key', b'other session'.ljust(32, b'!')),
              self.assertRaisesRegex(ValueError, 'does not match')):
            self.request(preview, request_id='resume-other-session')
        checkpoint = self.original_backup / 'staged-update.json'
        checkpoint.write_bytes(checkpoint.read_bytes() + b'\n')
        self.assertEqual(self.preview()['blockers'], ['final_stage_unconfirmed'])
        # Even with matching confirmation, the original approval binds the old bytes.
        (self.original_backup / 'staged-update.sha256').write_bytes(digest(checkpoint.read_bytes()).encode('ascii'))
        with self.assertRaisesRegex(ValueError, 'does not match'):
            self.request(preview, request_id='resume-changed-checkpoint')
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_no_activation(before)

    def test_changed_payload_refuses_before_claim_and_before_native_writes(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        self.payload.write_bytes(b'different fixture bytes\n')
        with self.assertRaises(ValueError) as refusal:
            self.request(preview)
        self.assertEqual(refusal.exception.bridge_failure['blockers'], ['staged_payload_reverification_failed'])
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_no_activation(before)

    def test_write_revocation_after_worker_refuses_before_claim(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        revoked = False
        run = self.ops.archive_verifier.run

        def verify(task, *args, **kwargs):
            nonlocal revoked
            result = run(task, *args, **kwargs)
            self.assertIs(task, verify_staged_payload)
            revoked = True
            return result

        def policy():
            if revoked:
                raise RuntimeError('Fixture revoked write permission')

        self.ops.write_policy_guard = policy
        with (patch.object(self.ops.archive_verifier, 'run', side_effect=verify),
              self.assertRaisesRegex(RuntimeError, 'revoked write permission') as refusal):
            self.request(preview)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.assert_no_activation(before)

    def test_running_tool_observed_during_worker_never_reaches_claim(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        run = self.ops.archive_verifier.run

        def verify(task, *args, **kwargs):
            result = run(task, *args, **kwargs)
            self.ops.running.add('Fixture tool')
            return result

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=verify),
              self.assertRaises(ValueError) as refusal):
            self.request(preview)
        self.assertIn('game_or_tool_running', refusal.exception.bridge_failure['blockers'])
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse((self.original_backup / RESUME_CLAIM).exists())
        self.ops.running.remove('Fixture tool')
        self.assert_no_activation(before)

    def test_handoff_rechecks_payload_after_claim_even_with_unchanged_size_and_mtime(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        write_json = staged_resume.write_json

        def write(path, record):
            write_json(path, record)
            if record['phase'] == 'activation_started':
                previous = self.payload.stat()
                self.payload.write_bytes(b'value=bad\n')
                os.utime(self.payload, ns=(previous.st_atime_ns, previous.st_mtime_ns))

        with (patch.object(staged_resume, 'write_json', side_effect=write),
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.request(preview)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(refusal.exception.bridge_failure['recovery_details']['original_job_id'], checkpoints.JOB_ID)
        self.assertTrue((self.original_backup / RESUME_CLAIM).exists())
        self.restart_receipts()
        result = self.preview()
        self.assertIn('resume_already_claimed', result['blockers'])
        self.assertNotIn('resume_token', result)
        self.assert_no_activation(before)

    def test_atomic_claim_allows_one_distinct_writer_and_survives_restart(self):
        self.interrupted_stage()
        folder, identity = _root(self.original_backup)
        stage = SimpleNamespace(backup=folder, backup_identity=identity)
        ready = Barrier(2)

        def reserve(job_id):
            ready.wait(timeout=5)
            try:
                recheck = staged_resume._claim_stage(stage, {'resume_job_id': job_id})
            except ValueError:
                return None
            recheck()
            return job_id

        with ThreadPoolExecutor(max_workers=2) as workers:
            claims = list(workers.map(reserve, ('first-writer', 'second-writer')))
        self.assertEqual(claims.count(None), 1)
        winner = next(value for value in claims if value is not None)
        self.assertEqual(json.loads((folder / RESUME_CLAIM).read_bytes())['resume_job_id'], winner)
        self.restart_receipts()
        result = self.preview()
        self.assertEqual(result['blockers'], ['resume_claim_unverifiable'])
        self.assertNotIn('resume_token', result)

    def test_claim_flush_failure_is_indeterminate_and_never_automatically_reused(self):
        preview = self.interrupted_stage()
        before = self.ops.snapshot()
        claim_stage = staged_resume._claim_stage

        def claim_with_failed_flush(*args):
            with patch.object(staged_resume.os, 'fsync', side_effect=OSError('Fixture flush failed')):
                return claim_stage(*args)

        with (patch.object(staged_resume, '_claim_stage', side_effect=claim_with_failed_flush),
              self.assertRaisesRegex(OSError, 'Fixture flush failed') as refusal):
            self.request(preview)
        self.assertFalse(refusal.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue((self.original_backup / RESUME_CLAIM).exists())
        self.restart_receipts()
        self.assertIn('resume_already_claimed', self.preview()['blockers'])
        self.assert_no_activation(before)

    def test_native_failure_links_both_backups_and_keeps_original_enabled(self):
        preview = self.interrupted_stage()
        change_active = self.organizer.ml.setActive

        def fail_before_disabling_original(name, enabled):
            if name == 'B' and enabled is False:
                raise RuntimeError('Fixture interruption before the previous version is disabled')
            return change_active(name, enabled)

        with (patch.object(self.organizer.ml, 'setActive', side_effect=fail_before_disabling_original),
              self.assertRaisesRegex(RuntimeError, 'Fixture interruption') as refusal):
            self.request(preview)
        failure = refusal.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(failure['recovery_details']['stage'], 'disable-previous-version')
        self.assertEqual(failure['recovery_details']['original_job_id'], checkpoints.JOB_ID)
        self.assertEqual(failure['recovery_details']['original_backup_id'], self.original_backup.name)
        new_backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((new_backup / RESUME_JOURNAL).read_bytes())['phase'], 'activation_started')
        self.assertTrue(self.ops.is_active('B'))
        self.assertTrue(self.ops.is_active('Replacement'))
        self.restart_receipts()
        retry = self.preview()
        self.assertEqual(retry['blockers'], ['resume_already_claimed'])
        self.assertEqual(retry['resume_job_id'], 'resume-first')
        self.assertNotIn('resume_token', retry)
        self.assertEqual(len(self.install_calls), 1)

    def test_successful_stage_only_update_never_authorizes_activation(self):
        result = checkpoints.StagedUpdateCheckpointTests.start_update(self, activate=False)
        stage = self.preview()
        self.assertTrue(result['installed'])
        self.assertEqual(stage['status'], 'staged_only')
        self.assertNotIn('resume_token', stage)
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))

    def assert_exchange_stops_resume(self, *, after_enable):
        preview = self.interrupted_stage()
        ml = self.organizer.ml
        move, enable = ml.setPriority, ml.setActive

        def move_and_swap(name, priority):
            moved = move(name, priority)
            if not after_enable:
                checkpoints.StagedUpdateCheckpointTests.exchange_folder(self, 'B')
            return moved

        def enable_and_swap(name, active):
            changed = enable(name, active)
            if after_enable and name == 'Replacement':
                checkpoints.StagedUpdateCheckpointTests.exchange_folder(self, 'B')
            return changed

        with (patch.object(ml, 'setPriority', side_effect=move_and_swap),
              patch.object(ml, 'setActive', side_effect=enable_and_swap) as calls,
              self.assertRaises((ValueError, RuntimeError))):
            self.request(preview)
        if after_enable:
            calls.assert_called_once_with('Replacement', True)
        else:
            calls.assert_not_called()
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(self.ops.is_active('Replacement'), after_enable)
        saved = (self.root / 'profile/modlist.txt').read_text().splitlines()
        self.assertIn('+B', saved)
        self.assertIn(('+Replacement' if after_enable else '-Replacement'), saved)
        self.restart_receipts()
        self.assertEqual(self.store['resume-first']['status'], 'failed')
        self.assertNotIn('resume_token', self.preview())

    def test_original_exchange_after_resume_priority_blocks_both_setters(self):
        self.assert_exchange_stops_resume(after_enable=False)

    def test_original_exchange_in_resume_enable_blocks_disable(self):
        self.assert_exchange_stops_resume(after_enable=True)

    def test_loose_file_changed_by_native_activation_callback_never_completes_resume(self):
        preview = self.interrupted_stage()
        stage_identity = _root(self.payload.parent)[1]
        change_active = self.organizer.ml.setActive

        def mutate_same_directory(name, enabled):
            result = change_active(name, enabled)
            if name == 'Replacement' and enabled is True:
                previous = self.payload.stat()
                self.payload.write_bytes(b'value=bad\n')
                os.utime(self.payload, ns=(previous.st_atime_ns, previous.st_mtime_ns))
            return result

        with (patch.object(self.organizer.ml, 'setActive', side_effect=mutate_same_directory),
              self.assertRaisesRegex(ValueError, 'changed after it was hashed') as refusal):
            self.request(preview)
        self.assertEqual(_root(self.payload.parent)[1], stage_identity)
        self.assertTrue(self.ops.is_active('Replacement'))
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(self.payload.read_bytes(), b'value=bad\n')
        failure = refusal.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        recovery = failure['recovery_details']
        self.assertEqual(recovery['stage'], 'recheck-staged-payload-before-disabling-original')
        self.assertEqual(recovery['observed_activation'], {
            'original': {'name': 'B', 'active': True},
            'replacement': {'name': 'Replacement', 'active': True},
        })
        self.assertIn('native activation', recovery['rollback_skipped_reason'])
        self.assertEqual(recovery['original_job_id'], checkpoints.JOB_ID)
        self.assertEqual(recovery['original_backup_id'], self.original_backup.name)
        new_backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual(json.loads((new_backup / RESUME_JOURNAL).read_bytes())['phase'], 'activation_started')
        self.restart_receipts()
        result = self.preview()
        self.assertEqual(result['blockers'], ['resume_already_claimed'])
        self.assertEqual(result['resume_job_id'], 'resume-first')
        self.assertNotIn('resume_token', result)
