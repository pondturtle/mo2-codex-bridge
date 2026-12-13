"""Nexus handoff uses fresh disk evidence without moving organizer calls off the GUI thread."""
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
from threading import Event, get_ident
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive, nexus_downloads
from mo2_codex_bridge.operations import Operations
import test_nexus_downloads as fixtures


class NexusStartEvidenceTests(TestCase):
    setUp = fixtures.DownloadsFixture.setUp
    open_bridge = fixtures.DownloadsFixture.open_bridge
    start = fixtures.DownloadsFixture.start
    retry = fixtures.DownloadsFixture.retry
    make_download = fixtures.DownloadsFixture.make_download

    def wait(self, predicate, timeout):
        stop = monotonic() + min(timeout / 1000, 10)
        while not predicate() and monotonic() < stop:
            sleep(0.001)
        self.assertTrue(predicate(), 'Fixture worker did not finish')
        return True

    def operations(self):
        ops = Operations(self.organizer, SimpleNamespace(ModState=fixtures.ModState, PluginState=fixtures.PluginState),
                         self.data, lambda: None)
        ops.nexus = self.bridge
        return ops

    def test_manual_handoff_refuses_archive_arriving_before_reservation(self):
        def revalidate():
            self.make_download('just-finished.zip')

        with self.assertRaisesRegex(ValueError, 'Downloads evidence changed before reservation'):
            self.start(mode='manual', revalidate=revalidate)
        self.assertFalse(self.bridge.store.exists())
        self.assertEqual(self.native.queued, [])

    def test_manual_handoff_withholds_url_on_same_signature_rewrite_after_reservation(self):
        item = self.make_download('competing.zip', file_id=41)
        sidecar = Path(str(item) + '.meta')
        original_time = sidecar.stat()
        reserve = self.bridge._reserve

        def reserve_then_rewrite(record):
            saved = reserve(record)
            sidecar.write_bytes(sidecar.read_bytes().replace(b'fileID=41', b'fileID=42'))
            os.utime(sidecar, ns=(original_time.st_atime_ns, original_time.st_mtime_ns))
            return saved

        with (patch.object(self.bridge, '_reserve', side_effect=reserve_then_rewrite),
              patch.object(nexus_archive, '_download_signature', return_value=['same-signature']),
              patch.object(nexus_archive, 'path_change_signature', return_value=['same-signature'])):
            outcome = self.start(mode='manual')
        self.assertEqual(outcome['status'], 'submission_blocked')
        self.assertFalse(outcome['new_download_submitted'])
        self.assertNotIn('url', outcome)
        duplicate = self.start(mode='manual')
        self.assertEqual(duplicate['download_id'], outcome['download_id'])
        self.assertNotIn('url', duplicate)
        self.assertEqual(self.native.queued, [])

    def test_premium_bulk_reads_use_worker_but_sdk_stays_on_owner(self):
        for index in range(1000):
            self.make_download(f'unrelated-{index}.zip', file_id=41)
        owner = get_ident()
        initial, release = Event(), Event()
        owner_calls = []
        reader_threads = []
        open_meta = nexus_archive._read_meta
        reread_meta = nexus_archive._metadata_matches
        prepare = self.native.prepare_queue

        def parse_meta(*args, **kwargs):
            reader_threads.append(get_ident())
            initial.set()
            self.assertTrue(release.wait(3))
            return open_meta(*args, **kwargs)

        def compare_meta(*args, **kwargs):
            reader_threads.append(get_ident())
            return reread_meta(*args, **kwargs)

        def queue(*args):
            owner_calls.append(get_ident())
            send = prepare(*args)

            def submit():
                owner_calls.append(get_ident())
                send()

            return submit

        def wait(predicate, timeout):
            self.assertEqual(get_ident(), owner)
            self.assertTrue(initial.wait(3))
            release.set()
            return self.wait(predicate, timeout)

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(self.bridge, 'wait_until', wait),
              patch.object(self.native, 'prepare_queue', side_effect=queue),
              patch.object(nexus_archive, '_read_meta', side_effect=parse_meta),
              patch.object(nexus_archive, '_metadata_matches', side_effect=compare_meta)):
            result = self.start(mode='premium', revalidate=lambda: owner_calls.append(get_ident()))
        self.assertEqual(result['status'], 'tracking_native_request')
        self.assertGreaterEqual(len(reader_threads), 1000)
        self.assertNotIn(owner, reader_threads)
        self.assertTrue(owner_calls)
        self.assertEqual(set(owner_calls), {owner})
        self.assertEqual([row[2] for row in self.native.queued], [42])

    def test_permission_revoked_during_first_worker_wait_refuses_cleanly(self):
        ops = self.operations()
        began, release = Event(), Event()
        inspect = nexus_downloads.inspect_nexus_submission

        def inspect_after_release(*args, **kwargs):
            began.set()
            self.assertTrue(release.wait(3))
            return inspect(*args, **kwargs)

        def disallow():
            raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')

        def revoke_then_wait(predicate, timeout):
            self.assertTrue(began.wait(3))
            ops.write_policy_guard = disallow
            release.set()
            return self.wait(predicate, timeout)

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(self.bridge, 'wait_until', revoke_then_wait),
              patch.object(nexus_downloads, 'inspect_nexus_submission', side_effect=inspect_after_release),
              self.assertRaisesRegex(RuntimeError, 'Changes are disabled') as refused):
            ops.dispatch('nexus_download', {'url': fixtures.FILE_URL, 'mode': 'premium', 'expected_profile': 'Test',
                                           'expected_revision': ops.snapshot()['revision']})
        self.assertEqual(refused.exception.bridge_failure['phase'], 'preflight')
        self.assertIs(refused.exception.bridge_failure['changes_may_have_occurred'], False)
        self.assertFalse(self.bridge.store.exists())
        self.assertEqual(self.native.queued, [])

    def test_new_filename_after_final_worker_proof_withholds_both_handoffs(self):
        for mode, file_id in [('premium', 42), ('manual', 43)]:
            with self.subTest(mode=mode):
                if mode == 'manual':
                    # Preserve the first blocked receipt without sharing its claim state.
                    self.bridge = self.open_bridge()
                grabbed, release = Event(), Event()
                check = nexus_downloads.revalidate_nexus_start_baseline
                native_reserve = self.bridge._reserve

                def reserve(record):
                    result = native_reserve(record)
                    grabbed.set()
                    return result

                def final_validation(*args, **kwargs):
                    result = check(*args, **kwargs)
                    if grabbed.is_set():
                        self.assertTrue(release.wait(3))
                    return result

                def wait_then_arrive(predicate, timeout):
                    if grabbed.is_set():
                        release.set()
                    self.wait(predicate, timeout)
                    if grabbed.is_set():
                        self.make_download(f'competing-{mode}.zip', file_id=file_id)
                    return True

                with (ThreadPoolExecutor(max_workers=1) as disk,
                      patch.object(self.bridge, 'disk_executor', disk),
                      patch.object(self.bridge, 'wait_until', wait_then_arrive),
                      patch.object(self.bridge, '_reserve', side_effect=reserve),
                      patch.object(nexus_downloads, 'revalidate_nexus_start_baseline', side_effect=final_validation)):
                    outcome = self.start(mode=mode, url=fixtures.FILE_URL.replace('file_id=42', f'file_id={file_id}'))
                self.assertEqual(outcome['status'], 'submission_blocked')
                self.assertFalse(outcome['new_download_submitted'])
                self.assertNotIn('url', outcome)
                self.assertIsNone(self.bridge._pacing_marker())
                self.assertEqual(self.native.queued, [])

    def test_permission_revoked_during_final_worker_wait_keeps_unsent_receipt(self):
        ops = self.operations()
        release = Event()
        check = nexus_downloads.revalidate_nexus_start_baseline

        def verify_after_release(*args, **kwargs):
            if self.bridge.store.exists():
                self.assertTrue(release.wait(3))
            return check(*args, **kwargs)

        def disallow():
            raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')

        def maybe_revoke(predicate, timeout):
            if self.bridge.store.exists():
                ops.write_policy_guard = disallow
                release.set()
            return self.wait(predicate, timeout)

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(self.bridge, 'wait_until', maybe_revoke),
              patch.object(nexus_downloads, 'revalidate_nexus_start_baseline', side_effect=verify_after_release)):
            result = ops.dispatch('nexus_download', {'url': fixtures.FILE_URL, 'mode': 'premium', 'expected_profile': 'Test',
                                                     'expected_revision': ops.snapshot()['revision']})
        self.assertEqual(result['status'], 'submission_blocked')
        self.assertFalse(result['new_download_submitted'])
        self.assertIsNotNone(self.bridge._read(result['download_id']))
        self.assertIsNone(self.bridge._pacing_marker())
        self.assertEqual(self.native.queued, [])

    def test_interrupted_worker_wait_cannot_reserve_or_queue(self):
        release = Event()
        inspect = nexus_downloads.inspect_nexus_submission

        def held(*args, **kwargs):
            self.assertTrue(release.wait(3))
            return inspect(*args, **kwargs)

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(self.bridge, 'wait_until', lambda predicate, timeout: False),
              patch.object(nexus_downloads, 'inspect_nexus_submission', side_effect=held)):
            try:
                with self.assertRaisesRegex(RuntimeError, 'verification did not finish'):
                    self.start(mode='premium')
            finally:
                release.set()
        self.assertFalse(self.bridge.store.exists())
        self.assertEqual(self.native.queued, [])

    def test_retry_uses_worker_and_readiness_proof_stays_out_of_receipt(self):
        prior = self.start(mode='premium')['download_id']
        owner = get_ident()
        observed = []
        capture = nexus_downloads.capture_retry_baseline
        revalidate = nexus_downloads.revalidate_retry_baseline

        def observe(function):
            def tracked(*args, **kwargs):
                observed.append(get_ident())
                return function(*args, **kwargs)
            return tracked

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(self.bridge, 'wait_until', self.wait),
              patch.object(nexus_downloads, 'capture_retry_baseline', side_effect=observe(capture)),
              patch.object(nexus_downloads, 'revalidate_retry_baseline', side_effect=observe(revalidate))):
            result = self.retry(prior)
        self.assertEqual(result['status'], 'tracking_native_request')
        self.assertEqual(len(observed), 2)
        self.assertNotIn(owner, observed)
        saved = self.bridge._read(result['download_id'])
        self.assertFalse(any(key.startswith('_') for key in saved['baseline']))
        self.assertEqual([row[2] for row in self.native.queued], [42, 42])
