"""Read-only staged recovery with real receipts and disposable MO2 fixtures."""

import ast
import json
import os
from pathlib import Path
from queue import Queue
from threading import Event, get_ident
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import test_bridge
from mo2_codex_bridge import nexus_file_identity, staged_payload
from mo2_codex_bridge.archive_worker import ArchiveVerifier, archive_identity
from mo2_codex_bridge.common import digest, legacy_snapshot_revision, write_json
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.nexus_archive import _root
from mo2_codex_bridge.operations import WRITE_ACTIONS
from test_staged_payload import fixture_proof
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
        self.before = {**self.ops.snapshot(), 'bridge_version': '0.3.0'}  # Schema 1 fixture.
        self.before['revision'] = legacy_snapshot_revision(self.before)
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
                                  'verified_revision': legacy_snapshot_revision(current),
                                  'state_sha256': stage_state_digest(current),
                                  'saved_profile_hashes': staged_profile_hashes(current),
                                  'proof': fixture_proof(self.archive, self.source, self.staged)})

    def finish_staged(self):
        self.job.update(status='done', result={'installed': True, 'name': _REPLACEMENT, 'active': False,
                                               'previous_mod': 'A', 'update_activated': False,
                                               'backup_id': _BACKUP})
        self.store.complete(self.job)

    def restart(self):
        self.ops.recovery_job = JobStore(self.ops.data).get

    def inspect(self):
        return self.ops.dispatch('inspect_staged_update', {'job_id': _JOB})

    def launch_fixture(self):
        source = Path(__file__).resolve().parents[1] / 'mo2_codex_bridge/plugin.py'
        tree = ast.parse(source.read_bytes(), filename=str(source))
        plugin = next(node for node in tree.body if isinstance(node, ast.ClassDef))
        selected = {'tick', 'before_run', 'finished_run'}
        methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in selected]
        cls = ast.ClassDef(name='LaunchFixture', bases=[], keywords=[], body=methods, decorator_list=[])
        refresh_rules, = [node for node in tree.body if isinstance(node, ast.Assign)
                          and any(isinstance(t, ast.Name) and t.id == '_REFRESH_INDEPENDENT' for t in node.targets)]
        module = ast.fix_missing_locations(ast.Module(body=[refresh_rules, cls], type_ignores=[]))
        ns = {'Event': Event, 'time': time, 'WRITE_ACTIONS': WRITE_ACTIONS,
              'dialogs': SimpleNamespace(accept_quick_install=lambda _: None),
              'QApplication': SimpleNamespace(activeModalWidget=lambda: None)}
        exec(compile(module, str(source), 'exec'), ns)
        owner = ns['LaunchFixture']()
        owner.ops = self.ops
        owner.jobs = {}
        owner.pending = Queue()
        owner.busy = False
        owner.stopping = False
        owner.refreshes = []
        owner.wait_for_native_idle = lambda: owner.refreshes.append(owner._tool_refresh)
        owner.active_staged_inspection = None
        owner.isActive = lambda: True
        owner.disable_epoch = 0
        owner.organizer = SimpleNamespace(pluginSetting=lambda *args: True)
        owner.name = lambda: 'Fixture bridge'
        owner.audit_job = lambda job: None
        owner.fail_job = lambda job, error, **details: self.fail(f'Unexpected bridge failure: {error}')

        class FixtureLaunches(set):
            def starting(self, executable):
                self.add(executable)

            def finished(self, executable, code):
                self.remove(executable)

        self.ops.running = FixtureLaunches()
        self.ops.staged_inspection_interruption = lambda: owner.active_staged_inspection
        return owner

    def submit_fixture(self, owner, action='inspect_staged_update', **params):
        request = 'fixture-preview'
        owner.jobs[request] = {'job_id': request, 'action': action, 'params': params,
                               'status': 'queued', 'created': time.monotonic()}
        owner.pending.put_nowait(request)
        owner.tick()
        self.assertIsNone(owner.active_staged_inspection)
        self.assertFalse(owner.busy)
        receipt = owner.jobs[request]
        self.assertEqual(receipt['status'], 'done')
        return receipt['result']

    def assert_launch_deferred(self, result):
        self.assertEqual(result['status'], 'deferred')
        self.assertEqual(result['reason'], 'tool_launch_during_inspection')
        self.assertFalse(result['verified'])
        self.assertFalse(result['eligible_for_resume_review'])
        self.assertEqual(result['backup_id'], _BACKUP)
        self.assertEqual(result['next_read_only_check'], {
            'action': 'inspect_staged_update', 'params': {'job_id': _JOB},
        })

    def test_allowed_launch_cancels_worker_and_scopes_interruption_to_one_preview(self):
        self.write_checkpoint()
        self.restart()
        owner = self.launch_fixture()
        entered = Event()
        stopped = Event()
        release = Event()
        self.addCleanup(release.set)
        phases = []
        self.ops.report_job_phase = phases.append
        caller = get_ident()
        snapshot_before = self.ops.snapshot()
        readback_before = {path: digest(path.read_bytes()) for path in self.root.rglob('*') if path.is_file()}

        def verify_until_cancelled(stage, proof, cancelled):
            entered.set()
            self.assertNotEqual(get_ident(), caller)
            self.assertTrue(cancelled.wait(3))
            stopped.set()
            self.assertTrue(release.wait(3))
            raise RuntimeError('Fixture worker cancelled')

        def launch_while_waiting(done, timeout):
            if entered.is_set() and release.is_set():
                verifier._future.result(timeout=3)
                return done()
            self.assertTrue(entered.wait(3))
            self.assertFalse(done())
            self.assertTrue(owner.before_run('Fixture tool'))
            owner.finished_run('Fixture tool', 0)
            self.assertFalse(self.ops.running)
            self.assertTrue(done())
            return True

        verifier = ArchiveVerifier(launch_while_waiting)
        self.addCleanup(verifier.close)
        self.ops.archive_verifier = verifier
        with patch('mo2_codex_bridge.staged_recovery.verify_staged_payload', verify_until_cancelled):
            result = self.submit_fixture(owner, job_id=_JOB)
        self.assert_launch_deferred(result)
        self.assertTrue(stopped.wait(3))
        self.assertEqual(phases, ['checking-staged-receipt', 'verifying-staged-payload'])

        cancelled_worker = verifier._future
        refresh = owner._tool_refresh
        self.assertIsNotNone(refresh)
        self.assertFalse(owner.refreshes)
        retry = self.submit_fixture(owner, **result['next_read_only_check']['params'])
        self.assertEqual(owner.refreshes, [refresh])
        self.assertIsNone(owner._tool_refresh)
        self.assertEqual(retry['status'], 'deferred')
        self.assertEqual(retry['reason'], 'staged_verification_worker_stopping')
        self.assertEqual(retry['next_read_only_check'], result['next_read_only_check'])
        self.assertFalse(retry['verified'])
        self.assertIs(verifier._future, cancelled_worker)

        release.set()
        cancelled_worker.exception(timeout=3)
        phases.clear()
        retried = self.submit_fixture(owner, **result['next_read_only_check']['params'])
        self.assertEqual(retried['status'], 'verified_stage')
        self.assertEqual(owner.refreshes, [refresh])
        self.assertEqual(phases, ['checking-staged-receipt', 'verifying-staged-payload',
                                  'rechecking-staged-evidence'])
        self.assertEqual(self.ops.snapshot(), snapshot_before)
        self.assertEqual({path: digest(path.read_bytes()) for path in self.root.rglob('*') if path.is_file()},
                         readback_before)

    def test_fast_exit_after_worker_finishes_still_invalidates_result(self):
        self.write_checkpoint()
        self.restart()
        owner = self.launch_fixture()

        def deliver_after_tool_exits(done, timeout):
            verifier._future.result(timeout=3)
            self.assertTrue(done())
            self.assertTrue(owner.before_run('Fixture tool'))
            owner.finished_run('Fixture tool', 0)
            self.assertFalse(self.ops.running)
            return True

        verifier = ArchiveVerifier(deliver_after_tool_exits)
        self.addCleanup(verifier.close)
        self.ops.archive_verifier = verifier
        self.assert_launch_deferred(self.submit_fixture(owner, job_id=_JOB))

    def test_busy_writes_and_other_reads_still_veto_launch_without_tracking_it(self):
        owner = self.launch_fixture()

        def attempt_launch(action, params):
            self.assertTrue(owner.busy)
            self.assertFalse(owner.before_run('Fixture tool'))
            self.assertFalse(self.ops.running)
            return {}

        with patch.object(self.ops, 'dispatch', side_effect=attempt_launch):
            for action in ('remove_mod', 'update_archive', 'snapshot'):
                with self.subTest(action=action):
                    self.submit_fixture(owner, action)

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
        original = next(row for row in self.ops.snapshot()['mods'] if row['name'] == 'A')
        original_before = next(row for row in self.before['mods'] if row['name'] == 'A')
        self.assertNotEqual(original['priority'], original_before['priority'])
        self.assertEqual(result['original']['priority'], original['priority'])
        self.assertEqual(result['original_priority_before_update'], original_before['priority'])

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

    def test_change_after_worker_completion_is_rejected_at_delivery(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run
        initial = self.payload.read_bytes()
        backup = self.staged / 'displaced.dds'

        def edit_same_size_and_mtime():
            before = self.payload.stat()
            self.payload.write_bytes(b'X' * len(initial))
            os.utime(self.payload, ns=(before.st_atime_ns, before.st_mtime_ns))

        def replace_with_identical_bytes():
            self.payload.rename(backup)
            self.payload.write_bytes(initial)
            backup.unlink()

        added = self.payload.with_name('added.dds')
        cases = (edit_same_size_and_mtime, replace_with_identical_bytes,
                 self.payload.unlink, lambda: added.write_bytes(b'New staged file'))
        for change in cases:
            with self.subTest(change=change):
                # Restore only the payload between cases. The checkpoint's
                # directory identity remains unchanged throughout.
                backup.unlink(missing_ok=True)
                added.unlink(missing_ok=True)
                self.payload.write_bytes(initial)

                def verify_then_change(*args):
                    result = run(*args)
                    change()
                    return result

                revision = self.ops.snapshot()['revision']
                with patch.object(self.ops.archive_verifier, 'run', side_effect=verify_then_change):
                    self.assert_manual('staged_payload_changed_after_verification')
                self.assertEqual(self.ops.snapshot()['revision'], revision)

    def test_new_reparse_point_evidence_is_rejected_at_delivery(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run
        lstat = Path.lstat
        verified = False

        def verify_then_link(*args):
            nonlocal verified
            evidence = run(*args)
            verified = True
            return evidence

        def stat_fixture(path):
            info = lstat(path)
            if verified and path == self.payload:
                return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=0x400, st_ino=info.st_ino,
                                       st_nlink=info.st_nlink)
            return info

        # On Windows the recheck reads attributes from the actual pinned
        # handle. Model the same reparse bit there, specifically on this leaf.
        class ReparseInfo(nexus_file_identity._FileBasicInfo):
            @property
            def attributes(self):
                return 0x400

        signature = staged_payload.path_change_signature

        def observe(path, **options):
            if verified and path == self.payload and os.name == 'nt':
                with patch.object(nexus_file_identity, '_FileBasicInfo', ReparseInfo):
                    return signature(path, **options)
            return signature(path, **options)

        with (patch.object(self.ops.archive_verifier, 'run', side_effect=verify_then_link),
              patch.object(staged_payload, 'path_change_signature', side_effect=observe),
              patch.object(Path, 'lstat', stat_fixture)):
            self.assert_manual('staged_payload_changed_after_verification')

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
            evidence = run(*args)
            record = json.loads(self.journal.read_bytes())
            record['phase'] = 'activation_started'
            write_json(self.journal, record)
            return evidence

        with patch.object(self.ops.archive_verifier, 'run', side_effect=change_journal):
            self.assert_manual('recovery_records_changed_during_verification')

    def test_worker_rechecks_profile_revision_after_verifying(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run

        def change_state(*args):
            evidence = run(*args)
            self.organizer.ml.setActive('B', False)
            return evidence

        with patch.object(self.ops.archive_verifier, 'run', side_effect=change_state):
            self.assert_manual('saved_stage_state_changed')

    def test_profile_disk_changes_during_worker_are_refused(self):
        self.write_checkpoint()
        self.restart()
        run = self.ops.archive_verifier.run
        profile_list = self.root / 'profile' / 'plugins.txt'

        def change_disk(*args):
            evidence = run(*args)
            profile_list.write_bytes(profile_list.read_bytes() + b'# External edit\n')
            return evidence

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
