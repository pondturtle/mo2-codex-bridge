"""Exercise edits within final evidence sampling and cancellation at worker handoff."""

import os
from threading import Event
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive, nexus_downloads
from mo2_codex_bridge.disk_work import PRIORITY_DRAIN_MS
import test_disk_work_coordination as disk_fixtures
import test_heavy_archive_reads as launch_fixtures
import test_nexus_downloads as download_fixtures
import test_nexus_transfer_start as transfer_fixtures


@skipUnless(os.name == 'nt', 'requires Windows Downloads directory notifications')
class NexusFinalObservationTests(TestCase):
    setUp = download_fixtures.DownloadsFixture.setUp
    open_bridge = download_fixtures.DownloadsFixture.open_bridge
    make_download = download_fixtures.DownloadsFixture.make_download
    start = download_fixtures.DownloadsFixture.start
    def create_downloads(self, ids):
        return [self.make_download(f'Fixture {name}.zip', file_id=file_id).with_suffix('.zip.meta')
                for name, file_id in zip('ABC', ids)]

    def edit_previously_sampled(self, signature_method, candidates, old_id, new_id, *, armed=lambda: True):
        original = getattr(nexus_archive, signature_method)
        sampled = []
        edited = []

        def sample(path, **kwargs):
            # Exercise directory notifications independently of RC7's
            # group pins. The real blocked-writer path has its own tests.
            kwargs.pop('held', None)
            signature = original(path, **kwargs)
            if armed():
                if sampled and path != sampled[0] and not edited:
                    previously_sampled = sampled[0]
                    directory_stamp = previously_sampled.parent.stat().st_mtime_ns
                    info = previously_sampled.stat()
                    with previously_sampled.open('r+b') as stream:
                        old = stream.read()
                        new = old.replace(f'fileID={old_id}'.encode(), f'fileID={new_id}'.encode())
                        self.assertNotEqual(new, old)
                        self.assertEqual(len(new), len(old))
                        stream.seek(0)
                        stream.write(new)
                    os.utime(previously_sampled, ns=(info.st_atime_ns, info.st_mtime_ns))
                    self.assertEqual(previously_sampled.stat().st_mtime_ns, info.st_mtime_ns)
                    self.assertEqual(previously_sampled.parent.stat().st_mtime_ns, directory_stamp)
                    edited.append(previously_sampled)
                if path in candidates:
                    sampled.append(path)
            return signature

        return patch.object(nexus_archive, signature_method, side_effect=sample), edited

    def check_lookup(self, ids, old_id, new_id, fresh_status):
        sidecars = self.create_downloads(ids)
        lookup = {'url': download_fixtures.FILE_URL}
        self.assertEqual(self.bridge.find_archive(lookup)['status'], 'checking_archive')
        edit, changes = self.edit_previously_sampled(
            'pinned_path_change_signature', {path for path, file_id in zip(sidecars, ids) if file_id == old_id},
            old_id, new_id)
        with edit:
            stale = self.bridge.find_archive(lookup)
        self.assertEqual(len(changes), 1)
        self.assertEqual(stale['status'], 'unverified', stale)
        self.assertNotIn('archive', stale)
        self.assertEqual(stale['next_read_only_check'], {'action': 'nexus_find_archive',
                                                       'params': {**lookup, 'file_id': 42}})
        self.assertEqual(self.bridge.find_archive(lookup)['status'], 'checking_archive')
        self.assertEqual(self.bridge.find_archive(lookup)['status'], fresh_status)
        self.assertEqual(self.native.queued, [])
        self.assertFalse(self.bridge.store.exists())

    def test_negative_observation_cannot_report_absence_after_in_place_sidecar_edit(self):
        self.check_lookup((41, 41, 41), 41, 42, 'verified')

    def test_unique_archive_cannot_be_delivered_after_competitor_changes_identity(self):
        self.check_lookup((41, 42, 41), 41, 42, 'ambiguous')

    def test_prior_ambiguity_is_not_reported_after_one_match_changes_identity(self):
        self.check_lookup((42, 42, 41), 42, 41, 'verified')

    def check_submission(self, mode):
        sidecars = self.create_downloads((41, 41, 41))
        reserved = []
        reserve = self.bridge._reserve

        def record_reservation(record):
            result = reserve(record)
            if result:
                reserved.append(record['download_id'])
            return result

        def at_final_handoff():
            return bool(reserved) if mode == 'manual' else self.bridge._pacing_path().exists()

        edit, changes = self.edit_previously_sampled('path_change_signature', set(sidecars), 41, 42,
                                                      armed=at_final_handoff)
        with edit, patch.object(self.bridge, '_reserve', side_effect=record_reservation):
            result = self.start(mode=mode)
        self.assertEqual(len(changes), 1)
        self.assertEqual(result['status'], 'submission_blocked', result)
        self.assertIs(result['new_download_submitted'], False)
        self.assertEqual(reserved, [result['download_id']])
        self.assertNotIn('url', result)
        self.assertEqual(result['next_read_only_check'], {'action': 'nexus_download_status',
                                                        'params': {'download_id': result['download_id']}})
        receipt = self.bridge._receipt_path(result['download_id'])
        receipt_bytes = receipt.read_bytes()
        repeated = self.start(mode=mode)
        self.assertEqual(repeated['download_id'], result['download_id'])
        self.assertNotIn('url', repeated)
        self.assertEqual(self.native.queued, [])
        self.assertEqual(receipt.read_bytes(), receipt_bytes)

    def test_manual_handoff_is_withheld_after_previously_sampled_sidecar_changes(self):
        self.check_submission('manual')

    def test_premium_queue_is_withheld_after_previously_sampled_sidecar_changes(self):
        self.check_submission('premium')

    def test_native_start_refuses_new_directory_entry_even_with_unchanged_timestamps(self):
        root, target = self.downloads, transfer_fixtures.TARGET
        baseline = nexus_archive.capture_archive_baseline(root, target)
        self.make_download('Exact.7z')
        self.assertIsNotNone(nexus_archive.capture_nexus_transfer_start(root, target, baseline))
        stamp = nexus_archive._directory_signature(root, baseline['root_identity'])
        scan = nexus_archive._scan
        scans = []

        def create_after_scan(*args, **kwargs):
            result = scan(*args, **kwargs)
            scans.append(result)
            if len(scans) == 2:
                (root / 'Unclassified entry').touch()
            return result

        with (patch.object(nexus_archive, '_directory_signature', return_value=stamp),
              patch.object(nexus_archive, '_scan', side_effect=create_after_scan)):
            self.assertIsNone(nexus_archive.capture_nexus_transfer_start(root, target, baseline))
        self.assertEqual(len(scans), 2)
        self.assertIsNotNone(nexus_archive.capture_nexus_transfer_start(root, target, baseline))


class NexusFinalDiskCoordinationTests(TestCase):
    @classmethod
    def setUpClass(cls):
        launch_fixtures.HeavyArchiveReadTests.setUpClass()
        cls.before_run = staticmethod(launch_fixtures.HeavyArchiveReadTests.before_run)

    def setUp(self):
        self.fixture = disk_fixtures.DiskCoordinationTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.addCleanup(self.fixture.doCleanups)

    def hold_final_recheck(self):
        f = self.fixture
        self.assertEqual(f.ops.dispatch('nexus_find_archive', f.lookup)['status'], 'checking_archive')
        f.ops.disk_work.optional_future.result(timeout=3)
        started, stopped, release = Event(), Event(), Event()

        def finish():
            release.set()
            worker = f.ops.disk_work.nexus_recheck
            if worker is not None:
                worker.result(timeout=3)

        self.addCleanup(finish)

        def hold(*args, cancelled, **kwargs):
            with f.local_archive.open('rb') as stream:
                self.assertEqual(stream.read(1), f.payload[:1])
                started.set()
                f.wait_for(lambda: cancelled() or release.is_set(), 4000)
                if cancelled():
                    stopped.set()
                self.assertTrue(release.wait(5))
            return False

        return patch.object(nexus_downloads, 'revalidate_existing_archive', new=hold), started, stopped, release

    def test_wait_expiry_cancels_recheck_but_keeps_slot_until_handles_close(self):
        f = self.fixture
        patch_check, started, stopped, release = self.hold_final_recheck()

        def timed_out(ready, limit):
            self.assertTrue(started.wait(3))
            self.assertFalse(ready())
            return False

        f.nexus.wait_until = timed_out
        try:
            with patch_check:
                first = f.ops.dispatch('nexus_find_archive', f.lookup)
            self.assertEqual(first['status'], 'unverified')
            self.assertEqual(first['next_read_only_check']['action'], 'nexus_find_archive')
            worker = f.ops.disk_work.nexus_recheck
            self.assertTrue(stopped.wait(1), 'Timeout did not cancel the exact recheck worker')
            self.assertTrue(worker.running())
            self.assertTrue(f.ops.status({}, None)['disk_work']['nexus_recheck_active'])
            f.ops.wait_until = lambda _ready, _limit: False
            with self.assertRaises(RuntimeError) as refusal:
                f.remove_fixture()
            self.assertEqual(refusal.exception.bridge_failure['reason'], 'disk_work_still_stopping')
            self.assertFalse((f.ops.data / 'backups').exists())
        finally:
            release.set()
        worker.result(timeout=3)
        f.nexus.wait_until = f.wait_for
        f.expect_original_archive()

    def test_read_only_recheck_yields_to_launch_without_yielding_a_native_write(self):
        f = self.fixture
        patch_check, started, stopped, release = self.hold_final_recheck()
        owner = SimpleNamespace(busy=True, active_job={'action': 'nexus_find_archive'},
                                ops=SimpleNamespace(nexus=f.nexus, disk_work=f.ops.disk_work,
                                                    running=SimpleNamespace(starting=f.ops.running.add)))

        def launch_in_wait(ready, _limit):
            self.assertTrue(started.wait(3))
            self.assertTrue(self.before_run(owner, 'Fixture optional tool.exe'))
            self.assertTrue(ready())
            self.assertTrue(stopped.wait(1))
            self.assertTrue(f.ops.disk_work.recheck_active)
            owner.active_job = {'action': 'nexus_download'}
            self.assertFalse(self.before_run(owner, 'Fixture blocked tool.exe'))
            return True

        f.nexus.wait_until = launch_in_wait
        try:
            with patch_check:
                deferred = f.ops.dispatch('nexus_find_archive', f.lookup)
            self.assertEqual((deferred['status'], deferred.get('reason')), ('deferred', 'game_or_tool_running'), deferred)
            self.assertNotIn('archive', deferred)
            self.assertEqual(f.ops.running, {'Fixture optional tool.exe'})
            worker = f.ops.disk_work.nexus_recheck
            self.assertTrue(worker.running())
        finally:
            release.set()
        worker.result(timeout=3)
        f.ops.running.clear()
        f.nexus.wait_until = f.wait_for
        f.expect_original_archive()

    def test_priority_drain_signals_a_final_recheck_before_creating_backup(self):
        f = self.fixture
        patch_check, started, stopped, release = self.hold_final_recheck()
        removals = []
        cancelled_at_drain = []

        def wait_for_priority(ready, limit):
            if limit == PRIORITY_DRAIN_MS:
                cancelled_at_drain.append(stopped.wait(1))
                self.assertTrue(cancelled_at_drain[-1], 'Priority drain did not cancel the active final recheck')
                self.assertFalse(ready())
                self.assertFalse((f.ops.data / 'backups').exists())
                release.set()
            return f.wait_for(ready, limit)

        def reenter_for_priority(ready, _limit):
            self.assertTrue(started.wait(3))
            removals.append(f.remove_fixture())
            return ready()

        f.ops.wait_until = wait_for_priority
        f.nexus.wait_until = reenter_for_priority
        try:
            with patch_check:
                result = f.ops.dispatch('nexus_find_archive', f.lookup)
            self.assertEqual(cancelled_at_drain, [True])
            self.assertEqual(len(removals), 1)
            self.assertTrue(removals[0]['removed'])
            self.assertFalse(removals[0]['payload_backup_created'])
            self.assertEqual(result['status'], 'unverified', result)
            self.assertFalse(f.ops.disk_work.recheck_active)
        finally:
            release.set()

    def test_manual_start_defers_without_scanning_or_reserving_until_optional_read_exits(self):
        f = self.fixture
        worker, stopped, release = f.hold_lookup()
        manual = {'mode': 'manual', 'url': download_fixtures.MOD_URL + '?file_id=43'}
        try:
            with patch.object(nexus_downloads, 'inspect_nexus_submission', wraps=nexus_downloads.inspect_nexus_submission) as scan:
                deferred = f.change('nexus_download', **manual)
                scan.assert_not_called()
            self.assertEqual((deferred['status'], deferred['reason']), ('deferred', 'disk_work_busy'), deferred)
            self.assertIs(deferred['new_download_submitted'], False)
            self.assertIn('provisional_download_id', deferred)
            self.assertNotIn('url', deferred)
            self.assertFalse(f.nexus.store.exists())
            self.assertTrue(worker.running())
        finally:
            f.nexus.cancel_archive_reads()
            release.set()
            worker.result(timeout=3)
        self.assertTrue(stopped.is_set())
        result = f.change('nexus_download', **manual)
        self.assertEqual(result['status'], 'awaiting_browser')
        self.assertEqual(result['download_id'], deferred['provisional_download_id'])
        repeated = f.change('nexus_download', **manual)
        self.assertEqual(repeated['download_id'], result['download_id'])
        self.assertNotIn('url', repeated)
        self.assertEqual(f.native.queued, [])
