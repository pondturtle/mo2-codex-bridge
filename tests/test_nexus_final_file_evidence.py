"""Exercise Nexus evidence changes after the final worker observation."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
from threading import get_ident
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive, nexus_downloads
import test_nexus_downloads as fixtures


class NexusFinalFileEvidenceTests(TestCase):
    setUp = fixtures.DownloadsFixture.setUp
    open_bridge = fixtures.DownloadsFixture.open_bridge
    start = fixtures.DownloadsFixture.start
    status = fixtures.DownloadsFixture.status
    retry = fixtures.DownloadsFixture.retry
    make_download = fixtures.DownloadsFixture.make_download

    def rewrite_in_place(self, path, original, replacement):
        before = path.stat()
        with path.open('r+b') as handle:
            data = handle.read()
            self.assertEqual(data.count(original), 1)
            changed = data.replace(original, replacement)
            self.assertEqual(len(changed), len(data))
            handle.seek(0)
            handle.write(changed)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        after = path.stat()
        self.assertEqual((after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns),
                         (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns))
        self.assertEqual(path.read_bytes(), changed)

    @staticmethod
    def sidecar(archive):
        return archive.with_name(archive.name + '.meta')

    @contextmanager
    def change_after_worker(self, operation, change, *, after_reservation=False):
        call = self.bridge._wait_for_disk
        changes = []
        if after_reservation:
            # Check that a later reservation has happened, regardless of
            # whether the fixture already has receipts from earlier calls.
            reserve = self.bridge._reserve
            reserved = []

            def track_reservation(record):
                result = reserve(record)
                if result:
                    reserved.append(record['download_id'])
                return result
        else:
            reserved = [None]

        def observe_then_change(function, *args, **kwargs):
            result = call(function, *args, **kwargs)
            if function is operation and result is True and reserved and not changes:
                change()
                changes.append(True)
            return result

        with patch.object(self.bridge, '_wait_for_disk', side_effect=observe_then_change):
            if after_reservation:
                with patch.object(self.bridge, '_reserve', side_effect=track_reservation):
                    yield
            else:
                yield
        self.assertEqual(changes, [True], 'Fixture never reached the final worker handoff')

    def assert_no_archive(self, response):
        self.assertIn(response['status'], {'unverified', 'checking_archive'})
        self.assertNotIn('archive', response)

    def assert_blocked_after_reservation(self, response):
        self.assertEqual(response['status'], 'submission_blocked')
        self.assertIs(response['new_download_submitted'], False)
        self.assertNotIn('url', response)
        self.assertIn('download_id', response)

    def test_exact_lookup_cannot_publish_checksum_after_same_size_edit(self):
        archive = self.make_download('Exact.zip')
        request = {'url': fixtures.FILE_URL}
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        with self.change_after_worker(nexus_downloads.revalidate_existing_archive,
                                      lambda: self.rewrite_in_place(archive, b'archive', b'changed')):
            result = self.bridge.find_archive(request)
        self.assert_no_archive(result)
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        current = self.bridge.find_archive(request)
        self.assertEqual(current['status'], 'verified')
        self.assertEqual(current['archive']['sha256'], sha256(b'changed').hexdigest())

    def test_tracked_lookup_cannot_publish_checksum_after_same_size_edit(self):
        initial = self.start(mode='premium')
        archive = self.make_download('Tracked.zip')
        request = {'download_id': initial['download_id']}
        self.assertEqual(self.bridge.status(request)['status'], 'checking_archive')
        with self.change_after_worker(nexus_downloads.revalidate_verified_archive,
                                      lambda: self.rewrite_in_place(archive, b'archive', b'changed')):
            result = self.bridge.status(request)
        self.assert_no_archive(result)
        self.assertNotIn('evidence', self.bridge.pacing)
        current = self.status(initial['download_id'])
        self.assertEqual(current['status'], 'verified')
        self.assertEqual(current['archive']['sha256'], sha256(b'changed').hexdigest())
        self.assertEqual(len(self.native.queued), 1)

    def test_exact_lookup_cannot_publish_stale_absence_after_sidecar_rewrite(self):
        archive = self.make_download('Competing.zip', file_id=41)
        request = {'url': fixtures.FILE_URL}
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        with self.change_after_worker(nexus_downloads.revalidate_existing_archive,
                                      lambda: self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42')):
            result = self.bridge.find_archive(request)
        self.assert_no_archive(result)
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        self.assertEqual(self.bridge.find_archive(request)['archive']['path'], str(archive))

    def test_tracked_lookup_cannot_confirm_idle_absence_after_sidecar_rewrite(self):
        initial = self.start(mode='premium')
        archive = self.make_download('Competing.zip', file_id=41)
        request = {'download_id': initial['download_id']}
        self.assertEqual(self.bridge.status(request)['status'], 'checking_archive')
        with self.change_after_worker(nexus_downloads.revalidate_retry_baseline,
                                      lambda: self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42')):
            result = self.bridge.status(request)
        self.assert_no_archive(result)
        self.assertNotIn('absent', self.bridge.pacing)
        self.assertEqual(self.status(initial['download_id'])['archive']['path'], str(archive))
        self.assertEqual(len(self.native.queued), 1)

    def test_manual_handoff_refuses_late_same_size_sidecar_rewrite(self):
        archive = self.make_download('Competing.zip', file_id=41)
        with self.change_after_worker(nexus_downloads.revalidate_nexus_start_baseline,
                                      lambda: self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42'),
                                      after_reservation=True):
            result = self.start(mode='manual')
        self.assert_blocked_after_reservation(result)
        self.assertNotIn('url', self.start(mode='manual'))
        self.assertEqual(self.native.queued, [])

    def test_premium_handoff_refuses_late_same_size_sidecar_rewrite(self):
        archive = self.make_download('Competing.zip', file_id=41)
        with self.change_after_worker(nexus_downloads.revalidate_nexus_start_baseline,
                                      lambda: self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42'),
                                      after_reservation=True):
            result = self.start(mode='premium')
        self.assert_blocked_after_reservation(result)
        self.assertIsNone(self.bridge._pacing_marker())
        self.assertEqual(self.native.queued, [])

    def test_approved_retry_refuses_late_same_size_sidecar_rewrite(self):
        initial = self.start(mode='premium')
        archive = self.make_download('Competing.zip', file_id=41)
        with self.change_after_worker(nexus_downloads.revalidate_retry_baseline,
                                      lambda: self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42'),
                                      after_reservation=True):
            result = self.retry(initial['download_id'])
        self.assert_blocked_after_reservation(result)
        self.assertEqual(result['previous_download_id'], initial['download_id'])
        self.assertEqual(self.bridge._pacing_marker(), initial['download_id'])
        self.assertEqual(len(self.native.queued), 1)

    def test_premium_handoff_refuses_sidecar_rewrite_after_pacing_record(self):
        archive = self.make_download('Competing.zip', file_id=41)
        write = nexus_downloads.atomic_write
        marker = self.bridge._pacing_path()
        writes = []

        def write_then_change(path, data, **kwargs):
            write(path, data, **kwargs)
            if path == marker and not writes:
                self.rewrite_in_place(self.sidecar(archive), b'fileID=41', b'fileID=42')
                writes.append(True)

        with patch.object(nexus_downloads, 'atomic_write', side_effect=write_then_change):
            result = self.start(mode='premium')
        self.assertEqual(writes, [True], 'Fixture never published the pacing record')
        self.assert_blocked_after_reservation(result)
        self.assertEqual(self.start(mode='premium')['download_id'], result['download_id'])
        self.assertEqual(self.native.queued, [])

    def test_tracked_lookup_does_not_publish_after_intervening_receipt_recheck(self):
        initial = self.start(mode='premium')
        self.make_download('Exact.zip')
        other = self.make_download('Competing.zip', file_id=41)
        request = {'download_id': initial['download_id']}
        self.assertEqual(self.bridge.status(request)['status'], 'checking_archive')
        existing = self.bridge._existing
        receipt_reads = []

        def read_then_change(record):
            result = existing(record)
            receipt_reads.append(record['download_id'])
            if len(receipt_reads) == 2:
                self.rewrite_in_place(self.sidecar(other), b'fileID=41', b'fileID=42')
            return result

        with patch.object(self.bridge, '_existing', side_effect=read_then_change):
            result = self.bridge.status(request)
        self.assertEqual(receipt_reads, [initial['download_id']] * 2)
        self.assert_no_archive(result)
        self.assertNotIn('evidence', self.bridge.pacing)
        self.assertEqual(self.status(initial['download_id'])['status'], 'ambiguous')
        self.assertEqual(len(self.native.queued), 1)

    def test_stable_lookup_returns_checksum_without_reading_payload_on_owner_thread(self):
        archive = self.make_download('Exact.zip')
        request = {'url': fixtures.FILE_URL}
        owner = get_ident()
        reads = []
        stable_read = nexus_archive._stable_read

        class RecordedStream:
            def __init__(self, stream):
                self.stream = stream

            def fileno(self):
                return self.stream.fileno()

            def read(self, size):
                reads.append(get_ident())
                return self.stream.read(size)

        @contextmanager
        def recorded_read(path, limit):
            with stable_read(path, limit) as (stream, size):
                yield RecordedStream(stream) if path == archive else stream, size

        with (ThreadPoolExecutor(max_workers=1) as disk,
              patch.object(self.bridge, 'executor', disk),
              patch.object(self.bridge, 'disk_executor', disk),
              patch.object(nexus_archive, '_stable_read', side_effect=recorded_read)):
            self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
            next(iter(self.bridge.existing_checks.values())).result(timeout=5)
            result = self.bridge.find_archive(request)
        self.assertEqual(result['status'], 'verified')
        self.assertEqual(result['archive']['sha256'], sha256(b'archive').hexdigest())
        self.assertTrue(reads)
        self.assertNotIn(owner, reads)

    def test_empty_unrelated_sidecar_is_excluded_only_while_it_stays_empty(self):
        exact = self.make_download('Exact.zip')
        other = self.make_download('Competing.zip', file_id=41)
        sidecar = self.sidecar(other)
        metadata = sidecar.read_bytes().replace(b'fileID=41', b'fileID=42')
        sidecar.write_bytes(b'')
        request = {'url': fixtures.FILE_URL}
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        self.assertEqual(self.bridge.find_archive(request)['archive']['path'], str(exact))
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        with self.change_after_worker(nexus_downloads.revalidate_existing_archive,
                                      lambda: sidecar.write_bytes(metadata)):
            self.assert_no_archive(self.bridge.find_archive(request))
        self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
        self.assertEqual(self.bridge.find_archive(request)['status'], 'ambiguous')

    def test_unreadable_ordinary_sidecar_cannot_establish_exact_absence(self):
        sidecar = self.sidecar(self.make_download('Competing.zip'))
        request = {'url': fixtures.FILE_URL}
        open_read = nexus_archive._read_handle

        def cannot_open(path, **kwargs):
            if path == sidecar:
                raise PermissionError('Fixture sidecar cannot be opened')
            return open_read(path, **kwargs)

        with patch.object(nexus_archive, '_read_handle', side_effect=cannot_open):
            self.assertEqual(self.bridge.find_archive(request)['status'], 'checking_archive')
            self.assert_no_archive(self.bridge.find_archive(request))

    def test_premium_handoff_rechecks_permission_after_pacing_record(self):
        write = nexus_downloads.atomic_write
        marker = self.bridge._pacing_path()
        allowed = True

        def write_then_revoke(path, data, **kwargs):
            nonlocal allowed
            write(path, data, **kwargs)
            if path == marker:
                allowed = False

        def permission():
            if not allowed:
                raise PermissionError('Write permission is off')

        with patch.object(nexus_downloads, 'atomic_write', side_effect=write_then_revoke):
            result = self.start(mode='premium', revalidate=permission)
        self.assertFalse(allowed)
        self.assert_blocked_after_reservation(result)
        self.assertEqual(self.native.queued, [])
