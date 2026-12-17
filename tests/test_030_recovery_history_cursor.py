"""Exercise bounded recovery history across multiple metadata-only calls."""

import json
import os
from unittest import TestCase, skipUnless
from unittest.mock import patch

from mo2_codex_bridge import recovery_history
from mo2_codex_bridge.common import write_json
import test_recovery_history as fixtures


class RecoveryHistoryCursorTests(TestCase):
    setUp = fixtures.RecoveryHistoryTests.setUp
    add_backup = fixtures.RecoveryHistoryTests.add_backup
    history = fixtures.RecoveryHistoryTests.history

    def cursor(self, page):
        cursor = page.get('next_cursor')
        self.assertIsInstance(cursor, str, 'The incomplete page must supply a continuation')
        return cursor

    def follow(self, page):
        cursor = self.cursor(page)
        check = page.get('next_read_only_check')
        self.assertIsInstance(check, dict)
        self.assertEqual(check['action'], 'search_recovery_history')
        self.assertEqual(check['params']['cursor'], cursor)
        return self.history(**check['params'])

    def cost(self, backup):
        job_id = json.loads((backup / 'job.json').read_bytes())['job_id']
        receipt = self.jobs._file(job_id).stat().st_size + 1
        return receipt + sum((backup.joinpath(name).stat().st_size + 1) * copies for name, copies in (
            ('job.json', 2), ('before.json', 1), ('staged-update.json', 2)))

    def test_exact_older_update_is_reachable_past_more_than_256_unrelated_backups(self):
        old, job = self.add_backup()
        self.add_backup(original='Artifact copy', replacement='Unrelated')
        for index in range(257):
            folder = self.backups / f'20261205-093001-{index:08x}'
            folder.mkdir()
            write_json(folder / 'job.json', {
                'schema': 1, 'job_id': f'unrelated-{index}', 'action': 'set_mod_active', 'backup_id': folder.name,
            })

        page = self.history(mod='Artifact', profile='Test')
        self.assertEqual(page['status'], 'partial')
        self.assertEqual(page['history'], [])
        self.assertEqual(page['coverage']['backups_scanned'], 256)
        self.assertTrue(page['coverage']['scan_limit_reached'])
        final = self.follow(page)
        self.assertEqual(final['status'], 'ok')
        self.assertEqual([(row['backup_id'], row['job_id']) for row in final['history']], [(old.name, job)])
        self.assertIsNone(final['next_cursor'])

    def test_result_limit_resumes_at_the_matching_row_seen_as_lookahead(self):
        oldest, _ = self.add_backup()
        self.add_backup(profile='Different profile')
        newest, _ = self.add_backup()

        page = self.history(mod='Artifact', profile='Test', limit=1)
        self.assertEqual([row['backup_id'] for row in page['history']], [newest.name])
        self.assertTrue(page['coverage']['more_matches'])
        final = self.history(mod='ARTIFACT', profile='test', limit=1, cursor=self.cursor(page))
        self.assertEqual([row['backup_id'] for row in final['history']], [oldest.name])
        self.assertIsNone(final['next_cursor'])

    def test_byte_budget_stops_then_rechecks_the_interrupted_folder(self):
        old, _ = self.add_backup()
        new, _ = self.add_backup()
        budget = max(self.cost(old), self.cost(new)) + (old / 'job.json').stat().st_size + 1
        with patch.object(recovery_history, '_READ_LIMIT', budget):
            page = self.history(mod='Artifact')
            self.assertTrue(page['coverage']['read_limit_reached'])
            self.assertEqual(page['coverage']['backups_scanned'], 2)
            self.assertNotIn('read_limit_blocked_backup_id', page['coverage'])
            self.assertEqual([row['backup_id'] for row in page['history']], [new.name])
            final = self.follow(page)
        self.assertEqual([row['backup_id'] for row in final['history']], [old.name])
        self.assertEqual(final['coverage']['backups_scanned'], 1)
        self.assertIsNone(final['next_cursor'])

    def test_backup_that_cannot_fit_a_fresh_budget_is_reported_and_older_pages_remain_available(self):
        old, _ = self.add_backup()
        oversized, _ = self.add_backup()
        before = oversized / 'before.json'
        before.write_bytes(before.read_bytes() + b' ' * 4096)
        with patch.object(recovery_history, '_READ_LIMIT', self.cost(old)):
            page = self.history(profile='Test')
            self.assertEqual(page['status'], 'partial')
            self.assertEqual(page['history'], [])
            self.assertEqual(page['coverage'].get('read_limit_blocked_backup_id'), oversized.name)
            final = self.follow(page)
        self.assertEqual([row['backup_id'] for row in final['history']], [old.name])
        self.assertIsNone(final['next_cursor'])

    def test_directory_cap_discloses_coverage_and_never_issues_a_misleading_cursor(self):
        self.add_backup()
        self.add_backup()
        with patch.object(recovery_history, '_ENTRY_LIMIT', 1):
            limited = self.history(profile='Test', limit=1)
        self.assertEqual(limited.get('continuation_blocker'), 'directory_limit_reached')

        page = self.history(profile='Test', limit=1)
        cursor = self.cursor(page)
        with patch.object(recovery_history, '_ENTRY_LIMIT', 1):
            for args in ({}, {'cursor': cursor}):
                with self.subTest(params=args):
                    limited = self.history(profile='Test', limit=1, **args)
                    self.assertEqual(limited['status'], 'partial')
                    self.assertTrue(limited['coverage']['directory_limit_reached'])
                    self.assertIsNone(limited['next_cursor'])
                    self.assertEqual(limited['continuation_blocker'], 'directory_limit_reached')
            self.assertEqual(limited['history'], [])

    def test_cursor_rejects_tampering_filter_changes_and_changed_inventory(self):
        old, _ = self.add_backup()
        self.add_backup()
        page = self.history(mod='Artifact', profile='Test', limit=1)
        cursor = self.cursor(page)
        tampered = cursor[:-1] + ('1' if cursor[-1] == '0' else '0')

        def verify_refused(token, profile, expected):
            result = self.history(cursor=token, mod='Artifact', profile=profile, limit=1)
            self.assertEqual(result['reason'], 'recovery_cursor_stale_or_mismatched')
            self.assertEqual(result['history'], [])
            self.assertIsNone(result['next_cursor'])
            self.assertEqual(result['next_read_only_check'], {'action': 'search_recovery_history',
                                                            'params': expected})

        original = {'mod': 'Artifact', 'profile': 'Test', 'limit': 1}
        verify_refused(tampered, 'Test', original)
        verify_refused(cursor, 'Other', {**original, 'profile': 'Other'})
        stable = self.follow(page)
        self.assertEqual([row['backup_id'] for row in stable['history']], [old.name])
        self.add_backup()
        verify_refused(cursor, 'Test', original)

    def test_cursor_cannot_be_reused_against_a_replaced_backup_root(self):
        self.add_backup()
        self.add_backup()
        page = self.history(profile='Test', limit=1)
        retired = self.backups.with_name('retired')
        self.backups.rename(retired)
        self.backups.mkdir()
        for folder in retired.iterdir():
            folder.rename(self.backups / folder.name)
        result = self.follow(page)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertEqual(result['history'], [])

    @skipUnless(os.name == 'nt', 'requires Windows backup directory notifications')
    def test_backup_added_during_a_page_invalidates_observation_even_with_matching_timestamps(self):
        self.add_backup()
        seen = []
        match = recovery_history._match_backup

        def append_after_check(*args):
            row = match(*args)
            if not seen:
                seen.append(self.add_backup()[0].name)
            return row

        with (patch.object(recovery_history, '_directory_signature', return_value=(), create=True),
              patch.object(recovery_history, '_match_backup', side_effect=append_after_check)):
            result = self.history(profile='Test')
        self.assertEqual(len(seen), 1)
        self.assertEqual(result['status'], 'unavailable')
        self.assertEqual(result['history'], [])
        self.assertIsNone(result['next_cursor'])
        self.assertEqual(self.history(profile='Test')['history'][0]['backup_id'], seen[0])
