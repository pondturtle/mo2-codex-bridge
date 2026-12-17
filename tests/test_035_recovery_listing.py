"""Exercise names-only recovery paging against real disposable Windows fixtures."""

import json
import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import recovery_history
from mo2_codex_bridge.job_store import JobStore
import test_recovery_history as fixtures


@unittest.skipUnless(os.name == 'nt', 'requires Windows recovery directory notifications')
class RecoveryListingTests(unittest.TestCase):
    def setUp(self):
        fixtures.RecoveryHistoryTests.setUp(self)
        self.active_profile = 'Test'
        self.ops.o = SimpleNamespace(
            profileName=lambda: self.active_profile,
            profilePath=lambda: str(self.root / 'profiles' / self.active_profile),
        )
        self.listings = recovery_history.RecoveryHistoryListings()
        self.addCleanup(self.listings.close)
        _, identity = recovery_history._root(self.backups)
        with recovery_history._pin_listing_root(self.backups, identity) as reusable:
            if not reusable:
                self.skipTest('the retained listing fixture requires supported local NTFS')

    add_backup = fixtures.RecoveryHistoryTests.add_backup

    def history(self, **params):
        self.ops.recovery_job = JobStore(self.root).cached_for_recovery
        return recovery_history.search_recovery_history(self.ops, params, listings=self.listings)

    def follow(self, page):
        self.assertIsNotNone(page['next_cursor'])
        return self.history(**page['next_read_only_check']['params'])

    def test_multi_page_history_enumerates_once_and_verifies_each_record(self):
        expected = [self.add_backup()[0].name for _ in range(8)]
        for index in range(500):
            folder = self.backups / f'20261205-093001-{index:08x}'
            folder.mkdir()
        before = sorted(path.name for path in self.backups.iterdir())
        with (patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names,
              patch.object(recovery_history, '_match_backup', wraps=recovery_history._match_backup) as check_record):
            page = self.history(mod='Artifact', profile='Test', limit=2)
            rows, pages, total_checked = page['history'][:], 1, page['coverage']['backups_scanned']
            watch = self.listings._entry.watch
            while page['next_cursor'] is not None:
                page = self.follow(page)
                rows.extend(page['history'])
                pages += 1
                total_checked += page['coverage']['backups_scanned']
        self.assertEqual(pages, 5)
        self.assertEqual([row['backup_id'] for row in rows], expected[::-1])
        enumerate_names.assert_called_once()
        self.assertEqual(check_record.call_count, total_checked)
        self.assertIsNone(self.listings._entry)
        self.assertIsNone(watch._handle)
        self.assertEqual(sorted(path.name for path in self.backups.iterdir()), before)

    def test_reuse_still_reads_changed_journal_and_job_receipt(self):
        oldest, _ = self.add_backup()
        resolved, job_id = self.add_backup()
        done, _ = self.add_backup()
        newest, _ = self.add_backup()
        with patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names:
            page = self.history(mod='Artifact', profile='Test', limit=1)
            self.assertEqual([row['backup_id'] for row in page['history']], [newest.name])
            # Change file content without changing the names in the listing.
            journal_path = done / 'staged-update.json'
            journal = json.loads(journal_path.read_bytes())
            journal['phase'] = 'completed'
            journal_path.write_text(json.dumps(journal), encoding='utf-8')
            job = self.jobs.get(job_id)
            job.update(status='done', result={'backup_id': resolved.name, 'update_activated': True})
            self.jobs.complete(job)
            self.assertTrue(job['receipt_recorded'])
            final = self.follow(page)
        enumerate_names.assert_called_once()
        self.assertEqual([row['backup_id'] for row in final['history']], [oldest.name])
        self.assertIsNone(final['next_cursor'])

    def test_changed_names_invalidate_reuse_even_when_directory_stamp_matches(self):
        self.add_backup()
        self.add_backup()
        with (patch.object(recovery_history, '_directory_signature', return_value=()),
              patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names):
            first = self.history(profile='Test', limit=1)
            watch = self.listings._entry.watch
            self.add_backup()
            next_page = self.follow(first)
        self.assertEqual(enumerate_names.call_count, 2)
        self.assertEqual(next_page['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertEqual(next_page['history'], [])
        self.assertIsNone(self.listings._entry)
        self.assertIsNone(watch._handle)

    def test_name_drift_while_serving_cached_page_withholds_results(self):
        for _ in range(3):
            self.add_backup()
        match = recovery_history._match_backup
        changed = []

        def append_after_record(*args):
            result = match(*args)
            if not changed:
                changed.append(self.add_backup()[0].name)
            return result

        with (patch.object(recovery_history, '_directory_signature', return_value=()),
              patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names):
            first = self.history(profile='Test', limit=1)
            watch = self.listings._entry.watch
            with patch.object(recovery_history, '_match_backup', side_effect=append_after_record):
                final = self.follow(first)
        self.assertEqual(len(changed), 1)
        enumerate_names.assert_called_once()
        self.assertEqual(final['reason'], 'backup_root_changed_or_unreadable')
        self.assertEqual(final['history'], [])
        self.assertIsNone(final['next_cursor'])
        self.assertIsNone(self.listings._entry)
        self.assertIsNone(watch._handle)

    def test_active_profile_and_session_changes_reject_old_cursor(self):
        self.add_backup()
        self.add_backup()
        first = self.history(profile='Test', limit=1)
        watch = self.listings._entry.watch
        self.active_profile = 'Other'
        self.assertEqual(self.follow(first)['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertIsNone(watch._handle)
        other = self.history(profile='Test', limit=1)
        watch = self.listings._entry.watch
        self.listings.close()
        self.assertIsNone(watch._handle)
        self.assertEqual(self.follow(other)['reason'], 'recovery_cursor_stale_or_mismatched')

    def test_interleaved_filters_evict_old_watch_without_breaking_its_cursor(self):
        for _ in range(2):
            self.add_backup()
            self.add_backup(original='Second mod', replacement='Second update')
        first = self.history(mod='Artifact', limit=1)
        first_watch = self.listings._entry.watch
        second = self.history(mod='Second mod', limit=1)
        second_watch = self.listings._entry.watch
        self.assertIsNone(first_watch._handle)
        stale = self.history(mod='Second mod', limit=1, cursor=first['next_cursor'])
        self.assertEqual(stale['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertIsNone(second_watch._handle)
        self.assertEqual(self.follow(first)['history'][0]['original'], 'Artifact')
        self.assertEqual(self.follow(second)['history'][0]['original'], 'Second mod')

    def test_expiry_closes_watch_and_cursor_can_rebuild_unchanged_listing(self):
        older, _ = self.add_backup()
        self.add_backup()
        with (patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names,
              patch.object(recovery_history, 'monotonic', return_value=10) as clock):
            first = self.history(profile='Test', limit=1)
            watch = self.listings._entry.watch
            clock.return_value += recovery_history._LISTING_TTL_SECONDS
            self.listings.prune()
            self.assertIsNone(watch._handle)
            self.assertIsNone(self.listings._entry)
            final = self.follow(first)
        self.assertEqual(enumerate_names.call_count, 2)
        self.assertEqual(final['history'][0]['backup_id'], older.name)
        self.assertIsNone(self.listings._entry)

    def test_lost_ntfs_proof_reenumerates_and_does_not_keep_watch(self):
        older, _ = self.add_backup()
        self.add_backup()
        with patch.object(recovery_history, '_backup_names', wraps=recovery_history._backup_names) as enumerate_names:
            first = self.history(profile='Test', limit=1)
            watch = self.listings._entry.watch
            with patch.object(recovery_history, 'supports_archive_hash_reuse', return_value=False):
                final = self.follow(first)
        self.assertEqual(enumerate_names.call_count, 2)
        self.assertEqual(final['history'][0]['backup_id'], older.name)
        self.assertIsNone(watch._handle)
        self.assertIsNone(self.listings._entry)

    def test_replaced_root_closes_watch_and_rejects_cursor_for_same_names(self):
        self.add_backup()
        self.add_backup()
        first = self.history(profile='Test', limit=1)
        watch = self.listings._entry.watch
        original = self.backups.with_name('retired')
        self.backups.rename(original)
        self.backups.mkdir()
        for folder in original.iterdir():
            folder.rename(self.backups / folder.name)
        next_page = self.follow(first)
        self.assertEqual(next_page['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertIsNone(watch._handle)
        self.assertIsNone(self.listings._entry)

    def test_limit_no_cursor_and_externally_switched_profile_do_not_retain_results(self):
        self.add_backup()
        self.add_backup()
        with patch.object(recovery_history, '_ENTRY_LIMIT', 1):
            limited = self.history(profile='Test', limit=1)
        self.assertEqual(limited['continuation_blocker'], 'directory_limit_reached')
        self.assertIsNone(limited['next_cursor'])
        self.assertIsNone(self.listings._entry)

        match = recovery_history._match_backup

        def read_then_switch(*args):
            result = match(*args)
            self.active_profile = 'Other'
            return result

        with patch.object(recovery_history, '_match_backup', side_effect=read_then_switch):
            result = self.history(profile='Test', limit=1)
        self.assertEqual(result['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertEqual(result['history'], [])
        self.assertIsNone(result['next_cursor'])
        self.assertIsNone(self.listings._entry)
