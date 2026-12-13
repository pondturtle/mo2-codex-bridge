"""Optional archive reads and authorized writes share per-instance admission."""

from concurrent.futures import Future
from hashlib import sha256
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_staged_recovery_preview as staged
from test_nexus_downloads import FILE_URL, MOD_URL, FakeNative
from test_operation_fixes import OperationFixture
from mo2_codex_bridge.disk_work import PRIORITY_DRAIN_MS
from mo2_codex_bridge.nexus_downloads import NexusDownloads


class DiskCoordinationTests(OperationFixture):
    def setUp(self):
        super().setUp()
        game = self.organizer.managedGame()
        game.gameNexusName = lambda: 'skyrimspecialedition'
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda *_: '2.5.2')
        self.enterContext(patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()))
        self.payload = b'exact offline Nexus archive'
        self.local_archive = self.root / 'downloads' / 'Fixture.7z'
        self.local_archive.write_bytes(self.payload)
        self.local_archive.with_suffix('.7z.meta').write_text(
            '[General]\nrepository=Nexus\ngameName=SkyrimSE\nmodID=91\nfileID=42\n'
            'paused=false\nremoved=false\n', encoding='utf-8')
        self.fixture_mod, self.old_lists = self.make_disposable()
        self.native = FakeNative()
        self.nexus = NexusDownloads(self.organizer, self.ops.data, native=self.native,
                                    catalog=lambda *_: self.fail('Optional verification contacted Nexus'),
                                    read_blocked=lambda: bool(self.ops.running))
        self.addCleanup(self.nexus.close)
        self.ops.nexus = self.nexus
        self.nexus.disk_work = self.ops.disk_work
        self.ops.wait_until = self.wait_for
        self.lookup = {'url': FILE_URL}

    @staticmethod
    def wait_for(ready, limit_ms):
        until = monotonic() + min(limit_ms / 1000, 3)
        while not ready() and monotonic() < until:
            sleep(0.001)
        return ready()

    def remove_fixture(self):
        return self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)

    def expect_original_archive(self):
        self.assertEqual(self.ops.dispatch('nexus_find_archive', self.lookup)['status'], 'checking_archive')
        worker = self.ops.disk_work.optional_future
        worker.result(timeout=3)
        checked = self.ops.dispatch('nexus_find_archive', self.lookup)
        self.assertEqual(checked['status'], 'verified', checked)
        self.assertEqual(checked['archive']['sha256'], sha256(self.payload).hexdigest())
        self.assertEqual(checked['archive']['path'], str(self.local_archive))

    def hold_lookup(self):
        started, canceled, release = Event(), Event(), Event()
        self.addCleanup(release.set)

        def held(_root, _target, *, cancelled):
            with self.local_archive.open('rb') as stream:
                self.assertEqual(stream.read(1), self.payload[:1])
                started.set()
                self.assertTrue(self.wait_for(cancelled, 4000), 'Worker was never canceled')
                canceled.set()
                self.assertTrue(release.wait(5), 'Worker did not receive its release signal')
            return None

        with patch.object(self.nexus, '_inspect_existing_archive', new=held):
            self.assertEqual(self.ops.dispatch('nexus_find_archive', self.lookup)['status'], 'checking_archive')
        self.assertTrue(started.wait(3))
        return self.ops.disk_work.optional_future, canceled, release

    def assert_deferred(self, response, action, params):
        self.assertEqual((response['status'], response['reason']), ('deferred', 'disk_work_busy'), response)
        self.assertEqual(response['next_read_only_check'], {'action': action, 'params': params})
        self.assertNotIn('archive', response)

    def test_backup_cancels_and_drains_reader_before_touching_recovery_folder(self):
        worker, canceled, release = self.hold_lookup()
        phases = []
        recovery = self.ops.data / 'backups'

        def wait(ready, limit_ms):
            if limit_ms == PRIORITY_DRAIN_MS:
                self.assertTrue(canceled.wait(3))
                self.assertFalse(ready())
                self.assertFalse(recovery.exists())
                self.assertEqual(self.ops.status({}, None)['disk_work']['priority_action'], 'remove_mod')
                deferred = self.ops.dispatch('nexus_find_archive', self.lookup)
                self.assert_deferred(deferred, 'nexus_find_archive', {'url': FILE_URL, 'file_id': 42})
                self.assertIs(self.ops.disk_work.optional_future, worker)
                release.set()
            return self.wait_for(ready, limit_ms)

        def phase(name):
            self.assertTrue(worker.done())
            phases.append(name)

        self.ops.wait_until = wait
        self.ops.report_job_phase = phase
        result = self.remove_fixture()
        self.assertIn('validating-removal-target', phases)
        self.assertTrue(result['removed'])
        self.assertFalse(result['payload_backup_created'])
        self.assertTrue((recovery / result['backup_id'] / 'saved-profile' / 'modlist.txt').is_file())
        self.assertFalse(self.fixture_mod.exists())
        self.assertEqual(len(list(recovery.iterdir())), 1)
        self.assertIsNone(self.ops.disk_work.priority_action)
        self.assertFalse(self.native.queued)
        self.expect_original_archive()

    def test_uncooperative_cancel_stops_write_before_backup_and_retains_admission(self):
        worker, canceled, release = self.hold_lookup()

        def premature_return(ready, limit_ms):
            self.assertEqual(limit_ms, PRIORITY_DRAIN_MS)
            self.assertTrue(canceled.wait(3))
            self.assertFalse(ready())
            return True  # Never take a wait callback's word for worker completion.

        self.ops.wait_until = premature_return
        with self.assertRaisesRegex(RuntimeError, 'still stopping') as error:
            self.remove_fixture()
        self.assertEqual(error.exception.bridge_failure['reason'], 'disk_work_still_stopping')
        self.assertEqual(error.exception.bridge_failure['phase'], 'preflight')
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertFalse((self.ops.data / 'backups').exists())
        self.assertTrue(self.fixture_mod.exists())
        self.assertIsNone(self.ops.disk_work.priority_action)
        self.assertTrue(self.ops.status({}, None)['disk_work']['optional_read_active'])
        self.assert_deferred(self.ops.dispatch('nexus_find_archive', self.lookup), 'nexus_find_archive',
                             {'url': FILE_URL, 'file_id': 42})
        self.assertIs(self.ops.disk_work.optional_future, worker)
        release.set()
        worker.result(timeout=3)
        self.expect_original_archive()

    def test_competing_optional_reads_defer_but_same_running_lookup_can_poll(self):
        worker, _, release = self.hold_lookup()
        self.assertEqual(self.ops.dispatch('nexus_find_archive', self.lookup)['status'], 'checking_archive')
        other = MOD_URL + '?tab=files&file_id=43'
        self.assert_deferred(self.ops.dispatch('nexus_find_archive', {'url': other}), 'nexus_find_archive',
                             {'url': other, 'file_id': 43})
        conflict = {'mod': 'A', 'offset': 1, 'scan_id': 'a' * 32}
        with patch.object(self.ops.conflict_scans, 'get', side_effect=AssertionError('Scan unexpectedly advanced')):
            self.assert_deferred(self.ops.dispatch('mod_conflicts', conflict), 'mod_conflicts', conflict)
        self.assertIn('origins_in_priority_order', self.ops.dispatch('file_conflict', {'path': 'Child.esp'}))
        self.assertEqual(len(self.nexus.existing_checks), 1)
        self.nexus.cancel_archive_reads()
        release.set()
        worker.result(timeout=3)

    def test_recheck_worker_timeout_retains_admission_until_actual_completion(self):
        running, release = Event(), Event()
        self.addCleanup(release.set)

        def check(*, cancelled):
            running.set()
            self.assertTrue(release.wait(5))

        def interrupted_wait(ready, _limit):
            self.assertTrue(running.wait(3))
            self.assertFalse(ready())
            return False

        self.nexus.wait_until = interrupted_wait
        with self.assertRaisesRegex(RuntimeError, 'did not finish'):
            self.nexus._wait_for_disk(check)
        worker = self.ops.disk_work.nexus_recheck
        self.assertTrue(worker.running())
        self.assertTrue(self.ops.status({}, None)['disk_work']['nexus_recheck_active'])
        self.assert_deferred(self.ops.dispatch('nexus_find_archive', self.lookup), 'nexus_find_archive',
                             {'url': FILE_URL, 'file_id': 42})
        self.ops.wait_until = lambda _ready, _limit: False
        with self.assertRaisesRegex(RuntimeError, 'still stopping'):
            self.remove_fixture()
        self.assertFalse((self.ops.data / 'backups').exists())
        release.set()
        worker.result(timeout=3)
        self.nexus.wait_until = self.wait_for
        self.expect_original_archive()

    def test_priority_drain_rechecks_profile_launch_and_permission_before_backup(self):
        original_profile = self.organizer.profileName
        for reason in ('profile', 'launch', 'permission'):
            with self.subTest(reason=reason):
                active = Future()
                active.set_running_or_notify_cancel()
                self.ops.disk_work.nexus_recheck = active

                def revoke():
                    raise PermissionError('Fixture revoked writes')

                def changed_during_wait(ready, limit_ms):
                    self.assertFalse(ready())
                    self.assertEqual(limit_ms, PRIORITY_DRAIN_MS)
                    if reason == 'profile':
                        self.organizer.profileName = lambda: 'Other profile'
                    elif reason == 'launch':
                        self.ops.running.add('Fixture MO2 tool')
                    else:
                        self.ops.write_policy_guard = revoke
                    active.set_result(None)
                    return True

                self.ops.wait_until = changed_during_wait
                try:
                    with self.assertRaises((ValueError, PermissionError)) as error:
                        self.remove_fixture()
                    failure = error.exception.bridge_failure
                    self.assertFalse(failure['changes_may_have_occurred'])
                    self.assertEqual(failure['phase'], 'preflight')
                    self.assertNotIn('backup_id', failure)
                    self.assertIsNone(self.ops.disk_work.priority_action)
                    self.assertFalse((self.ops.data / 'backups').exists())
                    self.assertTrue(self.fixture_mod.exists())
                finally:
                    self.organizer.profileName = original_profile
                    self.ops.write_policy_guard = None
                    self.ops.running.clear()

    def test_previous_archive_worker_remains_accounted_for_after_a_wait_timeout(self):
        active = Future()
        active.set_running_or_notify_cancel()
        self.ops.archive_verifier._future = active
        self.assert_deferred(self.ops.dispatch('nexus_find_archive', self.lookup), 'nexus_find_archive',
                             {'url': FILE_URL, 'file_id': 42})
        self.assertTrue(self.ops.status({}, None)['disk_work']['archive_worker_active'])
        self.ops.wait_until = lambda _ready, _limit: False
        with self.assertRaisesRegex(RuntimeError, 'still stopping'):
            self.remove_fixture()
        self.assertFalse((self.ops.data / 'backups').exists())
        active.set_result(None)
        self.ops.wait_until = self.wait_for
        self.assertTrue(self.remove_fixture()['removed'])

    def test_tracked_status_deferral_preserves_existing_download_receipt(self):
        params = {'mode': 'manual', 'url': MOD_URL + '?tab=files&file_id=43'}
        submitted = self.change('nexus_download', **params)
        tracked = {'download_id': submitted['download_id']}
        receipt = self.nexus._receipt_path(tracked['download_id'])
        recorded = receipt.read_bytes()
        worker, _, release = self.hold_lookup()
        self.assert_deferred(self.ops.dispatch('nexus_download_status', tracked), 'nexus_download_status', tracked)
        self.assertEqual(receipt.read_bytes(), recorded)
        self.assertFalse(self.native.queued)
        self.nexus.cancel_archive_reads()
        release.set()
        worker.result(timeout=3)


class StagedReadAdmissionTests(TestCase):
    def test_staged_read_defers_before_payload_worker_and_can_repeat(self):
        fixture = staged.StagedRecoveryPreviewTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        fixture.write_checkpoint()
        fixture.restart()
        busy = Future()
        busy.set_running_or_notify_cancel()
        fixture.ops.disk_work.optional_future = busy
        params = {'job_id': staged._JOB}
        with patch.object(fixture.ops.archive_verifier, 'run', side_effect=AssertionError('Worker scheduled')):
            blocked = fixture.ops.dispatch('inspect_staged_update', params)
        self.assertEqual((blocked['status'], blocked['reason']), ('deferred', 'disk_work_busy'))
        self.assertEqual(blocked['next_read_only_check'], {'action': 'inspect_staged_update', 'params': params})
        self.assertFalse(blocked['verified'])
        busy.set_result(None)
        self.assertEqual(fixture.ops.dispatch('inspect_staged_update', params)['status'], 'verified_stage')
