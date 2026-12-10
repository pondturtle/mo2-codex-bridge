"""Exercise preview admission, watch scope and disk budgets on disposable files."""

import os
import time
from threading import Event
from unittest import TestCase, skipUnless
from unittest.mock import patch

import test_036_recovery_cleanup_preview as fixture_module
import test_staged_recovery_preview as staged_fixture
from mo2_codex_bridge import recovery_retention
from mo2_codex_bridge.archive_worker import ArchiveVerifier


_ACTION = 'preview_recovery_cleanup'
_PARAMS = {'older_than_days': 30}


@skipUnless(os.name == 'nt', 'Recovery cleanup uses local NTFS evidence')
class PreviewExecutionTests(TestCase):
    def setUp(self):
        self.fixture = fixture_module.RecoveryCleanupPreviewTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.ops = self.fixture.ops
        self.ops.data.mkdir(exist_ok=True)

    def test_preview_yields_to_a_launch_and_keeps_draining_worker_admission(self):
        owner = staged_fixture.StagedRecoveryPreviewTests.launch_fixture(self)
        self.ops.cleanup_preview_interruption = lambda: owner.active_cleanup_preview
        entered, noticed, release = Event(), Event(), Event()
        observed = []
        self.addCleanup(release.set)

        def held_worker(data, game, days, watch, cancelled):
            observed.append(watch)
            entered.set()
            if cancelled.wait(3):
                noticed.set()
                release.wait(3)
            return {'complete': True, 'candidates': [{'backup_id': 'must-never-be-delivered'}]}

        def launch(done, timeout):
            self.assertTrue(entered.wait(3))
            self.assertFalse(done())
            self.assertTrue(owner.before_run('Fixture tool.exe'))
            owner.finished_run('Fixture tool.exe', 0)
            self.assertFalse(self.ops.running)
            return done()

        verifier = ArchiveVerifier(launch)
        self.addCleanup(verifier.close)
        self.ops.archive_verifier = verifier
        submit = staged_fixture.StagedRecoveryPreviewTests.submit_fixture

        with patch.object(recovery_retention, '_scan_cleanup_preview', side_effect=held_worker):
            result = submit(self, owner, action=_ACTION, **_PARAMS)
        self.assertEqual(result, {'status': 'deferred', 'reason': 'tool_launch_during_preview',
                                  'next_read_only_check': {'action': _ACTION, 'params': _PARAMS}})
        self.assertIsNone(owner.active_cleanup_preview)
        self.assertTrue(noticed.wait(3))
        self.assertTrue(all(watch._handle is not None for watch in observed[0].watches))
        with self.assertRaises(recovery_retention.PreviewLimited):
            with observed[0].worker_read():
                self.fail('An abandoned observation was acquired again')
        self.assertEqual(self.ops.dispatch(_ACTION, _PARAMS)['reason'], 'disk_work_busy')
        self.assertFalse(self.ops.running)
        release.set()
        verifier._future.result(timeout=3)
        self.assertTrue(self.ops.disk_work.read_available())
        self.assertTrue(all(watch._handle is None for watch in observed[0].watches))

    def test_unrelated_audit_is_ignored_but_new_receipt_invalidates_current_preview(self):
        older = self.fixture.install_at_age('Older', 50)
        self.fixture.install_at_age('Newer', 5)
        run = self.ops.archive_verifier.run
        stable = []

        def concurrent_audit(worker, *args, **kwargs):
            result = run(worker, *args, **kwargs)
            with (self.ops.data / 'audit.jsonl').open('ab') as stream:
                stream.write(b'{"action":"installer_state"}\n')
                stream.flush()
                os.fsync(stream.fileno())
            stable.extend(result['candidates'])
            return result

        with patch.object(self.ops.archive_verifier, 'run', side_effect=concurrent_audit):
            result = self.fixture.preview()
        self.assertEqual(result['candidates'], stable)
        self.assertEqual([row['backup_id'] for row in stable], [older.name])
        self.assertEqual(result['result_scope'], 'point_in_time')
        self.assertIsNotNone(result['verified_at_utc'])
        self.assertEqual(result['next_read_only_check'], {'action': _ACTION, 'params': _PARAMS})

        def competing_receipt(worker, *args, **kwargs):
            result = run(worker, *args, **kwargs)
            watch = args[-1]
            self.fixture.store.reserve({'action': 'install_archive', 'job_id': 'competing', 'params': {}},
                                       mutation=True)
            deadline = time.monotonic() + 1
            while watch.current() and time.monotonic() < deadline:
                time.sleep(0.005)
            return result

        with patch.object(self.ops.archive_verifier, 'run', side_effect=competing_receipt):
            changed = self.fixture.preview()
        self.assertEqual(changed['issues'], ['bridge_data_or_launch_state_changed'])
        self.assertEqual(changed['candidates'], [])
        self.assertIsNone(changed['verified_at_utc'])

    def test_review_byte_fixture_fits_after_recheck_uses_file_identity_only(self):
        backups = [self.fixture.install_at_age(f'Bulk{i}', 60 - i) for i in range(7)]
        for backup in backups:
            path = backup / 'before.json'
            stamp = path.stat().st_mtime_ns
            path.write_bytes(path.read_bytes().ljust(3_670_016, b' '))
            os.utime(path, ns=(stamp, stamp))
        with patch.object(recovery_retention, '_proof_file', wraps=recovery_retention._proof_file) as reads:
            result = self.fixture.preview()
        self.assertTrue(result['complete'], result)
        self.assertEqual(len(result['candidates']), 6, result)
        self.assertEqual([call.args[0].name for call in reads.call_args_list].count('before.json'), 7)

        with patch.object(recovery_retention, '_READ_LIMIT', 8 * 1024 * 1024):
            byte_limit = self.fixture.preview()
        with patch.object(recovery_retention, '_ENTRY_LIMIT', 1):
            entry_limit = self.fixture.preview()
        self.assertEqual(byte_limit['issues'], ['read_byte_limit'])
        self.assertIn('install_evidence_incomplete', {row['reason'] for row in byte_limit['protected']})
        self.assertEqual(entry_limit['issues'], ['entry_count_limit'])
        for limited in (byte_limit, entry_limit):
            self.assertFalse(limited['complete'])
            self.assertEqual(limited['candidates'], [])
            self.assertIsNone(limited['verified_at_utc'])

    def test_native_file_change_time_vetoes_a_same_size_timestamp_restored_edit(self):
        older = self.fixture.install_at_age('Older', 50)
        self.fixture.install_at_age('Newer', 5)
        original_recheck = recovery_retention._recheck_install_documents

        def recheck(folder, proof, budget):
            if folder == older:
                path = older / 'saved-profile' / 'modlist.txt'
                stat = path.stat()
                raw = path.read_bytes()
                self.assertIn(b'+A', raw)
                path.write_bytes(raw.replace(b'+A', b'-A', 1))
                os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
                self.assertEqual(path.stat().st_mtime_ns, stat.st_mtime_ns)
                self.assertEqual(path.stat().st_size, stat.st_size)
            original_recheck(folder, proof, budget)

        # Isolate the per-file proof from the independent watcher veto.
        with (patch.object(recovery_retention.CleanupObservation, 'current', return_value=True),
              patch.object(recovery_retention, '_recheck_install_documents', side_effect=recheck)):
            result = self.fixture.preview()
        self.assertIn('install_evidence_changed', result['issues'])
        self.assertEqual(result['candidates'], [])
