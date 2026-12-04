"""Read-only evidence must still describe the exact archive at delivery."""
import json
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch

from mo2_codex_bridge import nexus_archive
import test_nexus_downloads as download_fixtures


class ExistingArchiveFreshnessTests(TestCase):
    def setUp(self):
        self.fixture = download_fixtures.DownloadsFixture()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.bridge = self.fixture.bridge
        self.params = {'url': download_fixtures.FILE_URL}

    def begin(self):
        result = self.bridge.find_archive(self.params)
        self.assertEqual(result['status'], 'checking_archive')
        self.assertEqual(result['next_read_only_check']['action'], 'nexus_find_archive')

    def reject_stale(self):
        result = self.bridge.find_archive(self.params)
        self.assertEqual(result['status'], 'unverified')
        self.assertNotIn('archive', result)
        self.assertEqual(result['next_read_only_check']['action'], 'nexus_find_archive')
        self.assertEqual(result['next_read_only_check']['params']['file_id'], 42)
        self.assertNotIn('_classification_proof', json.dumps(result))
        self.assertFalse(self.bridge.store.exists())
        self.assertEqual(self.fixture.native.requests + self.fixture.native.queued, [])

    def test_archive_completed_between_absence_scan_and_delivery(self):
        self.begin()
        completed = self.fixture.make_download('Just finished.zip')
        self.reject_stale()
        self.begin()
        self.assertEqual(self.bridge.find_archive(self.params)['archive']['path'], str(completed))

    def test_absence_proof_rejects_same_signature_metadata_identity_change(self):
        archive = self.fixture.make_download('Existing.zip', file_id=41)
        meta = archive.with_name(archive.name + '.meta')
        before = meta.stat()
        # Model a Windows timestamp collision reliably instead of racing the clock.
        with patch.object(nexus_archive, '_handle_signature', return_value=['unchanged']):
            self.begin()
            meta.write_bytes(meta.read_bytes().replace(b'fileID=41', b'fileID=42'))
            os.utime(meta, ns=(before.st_atime_ns, before.st_mtime_ns))
            self.assertEqual(meta.stat().st_size, before.st_size)
            self.reject_stale()

    def test_partial_completed_between_scan_and_delivery(self):
        partial = self.fixture.make_download('Transition.zip', incomplete=True)
        self.begin()
        partial.unlink()
        partial.with_name(partial.name + '.meta').unlink()
        self.fixture.make_download('Transition.zip')
        self.reject_stale()

    def test_ambiguity_resolved_between_scan_and_delivery(self):
        selected = self.fixture.make_download('First.zip')
        moved = self.fixture.make_download('Second.zip')
        self.begin()
        moved.unlink()
        moved.with_name(moved.name + '.meta').unlink()
        self.reject_stale()
        self.begin()
        self.assertEqual(self.bridge.find_archive(self.params)['archive']['path'], str(selected))

    def test_downloads_scope_checked_after_disk_revalidation(self):
        self.fixture.make_download('Exact.zip')
        self.begin()
        new_root = Path(self.fixture.root) / 'new-downloads'
        new_root.mkdir()
        wait = self.bridge._wait_for_disk

        def revalidate_then_move(*args, **kwargs):
            result = wait(*args, **kwargs)
            self.assertTrue(result)
            self.fixture.organizer.downloadsPath = lambda: str(new_root)
            return result

        with patch.object(self.bridge, '_wait_for_disk', side_effect=revalidate_then_move):
            self.reject_stale()

    def test_existing_downloads_root_replaced_under_same_path(self):
        self.fixture.make_download('Exact.zip')
        self.begin()
        downloads = self.fixture.downloads
        wait = self.bridge._wait_for_disk

        def revalidate_then_replace(*args, **kwargs):
            result = wait(*args, **kwargs)
            self.assertTrue(result)
            downloads.rename(downloads.with_name('old-downloads'))
            downloads.mkdir()
            return result

        with patch.object(self.bridge, '_wait_for_disk', side_effect=revalidate_then_replace):
            self.reject_stale()

    def test_exact_filename_arriving_after_worker_refuses_old_absence(self):
        wait = self.bridge._wait_for_disk

        def revalidate_then_complete(*args, **kwargs):
            result = wait(*args, **kwargs)
            self.assertTrue(result)
            self.fixture.make_download('Exact file.zip')
            return result

        # An entry can arrive within the same filesystem timestamp tick.
        with patch.object(nexus_archive, '_directory_signature', return_value=['unchanged']):
            self.begin()
            with patch.object(self.bridge, '_wait_for_disk', side_effect=revalidate_then_complete):
                self.reject_stale()
