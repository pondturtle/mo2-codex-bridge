"""Exercise history decisions, bounded reads and actual compact continuations."""

from copy import deepcopy
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import mcp_server as mcp
from mo2_codex_bridge import agent_reads, recovery_history as history, staged_recovery as staged
from mo2_codex_bridge.common import digest, write_json
import test_041_mcp_replies as replies
import test_recovery_history as fixtures


class HistoryTests(TestCase):
    setUp = fixtures.RecoveryHistoryTests.setUp
    add_backup = fixtures.RecoveryHistoryTests.add_backup
    history = fixtures.RecoveryHistoryTests.history

    def test_strict_read_once_then_reread_exact_bytes(self):
        for checkpoint in (True, False):
            with self.subTest(checkpoint=checkpoint):
                backup, _ = self.add_backup(profile=str(checkpoint), write_checkpoint=checkpoint)
                reads, parses = [], []
                stable, loads = staged._stable_read, json.loads

                def observe(path, *args, **kwargs):
                    if path.parent == backup:
                        reads.append(path.name)
                    return stable(path, *args, **kwargs)

                def decode(raw, *args, **kwargs):
                    parses.append(raw)
                    return loads(raw, *args, **kwargs)

                with (patch.object(staged, '_stable_read', observe),
                      patch.object(json, 'loads', decode)):
                    page = self.history(profile=str(checkpoint))
                self.assertEqual(len(page['history']), 1)
                for name in ('job.json', 'staged-update.json'):
                    self.assertEqual(reads.count(name), 2)
                    if (backup / name).exists():
                        self.assertEqual(parses.count((backup / name).read_text('utf-8')), 1)

    def test_equivalent_rewrite_and_checkpoint_appearance_are_not_stable(self):
        for name, present in (('job.json', True), ('staged-update.json', True), ('staged-update.json', False)):
            with self.subTest(name=name, present=present):
                profile = f'Case {self.sequence}'
                backup, _ = self.add_backup(profile=profile, write_checkpoint=present)
                path = backup / name
                original = history.validate_backup_snapshot

                def rewrite(before):
                    original(before)
                    if before['profile'] == profile:
                        path.write_bytes(path.read_bytes() + b' ' if present else b'{}')

                with patch.object(history, 'validate_backup_snapshot', rewrite):
                    page = self.history(profile=profile)
                if not present and page['status'] == 'unavailable':  # Directory change observed on Windows.
                    self.assertEqual(page['reason'], 'backup_root_changed_or_unreadable')
                    self.assertEqual(page['history'], [])
                    continue
                self.assertEqual(page['status'], 'partial')
                self.assertEqual(page['history'], [])
                self.assertGreaterEqual(page['coverage']['unreadable_backups'], 1)
                self.assertIn('mo2_job', page['message'])

    def test_surviving_failure_is_visible_even_with_verified_resume(self):
        backup, job = self.add_backup()
        resume, new_job = self.add_backup(action=staged.RESUME_ACTION, write_checkpoint=False)
        claim = dict(schema=1, action=staged.RESUME_ACTION, phase='activation_claimed',
                     job_id=job, backup_id=backup.name,
                     checkpoint_sha256=digest((backup / 'staged-update.json').read_bytes()),
                     revision='b' * 64, payload_sha256='a' * 64,
                     resume_job_id=new_job, resume_backup_id=resume.name)
        write_json(backup / staged.RESUME_CLAIM, claim)
        write_json(resume / staged.RESUME_JOURNAL, dict(claim, phase='completed'))
        done = self.jobs[new_job]
        done.update(status='done', result=dict(
            backup_id=resume.name, original_job_id=job, original_backup_id=backup.name,
            resume_job_id=new_job, resume_backup_id=resume.name, name='Artifact Update',
            active=True, previous_mod_active=False, previous_mod_preserved=True,
            update_activated=True, payload_sha256='a' * 64))
        self.jobs.complete(done)
        self.assertEqual(self.history(mod='Artifact')['history'], [])
        write_json(backup / 'error.json', dict(action='update_archive', backup_id=backup.name,
                   recovery_details={'checkpoint_invalidation_failed': True}))
        row, = self.history(mod='Artifact')['history']
        self.assertEqual(row['disposition'], 'manual_review')
        self.assertEqual(row['blocker'], 'checkpoint_invalidation_failed')
        self.assertEqual(row['resume_blocker'], 'staged_resume_already_completed')
        self.assertEqual(row['resume_job_id'], new_job)
        self.assertEqual(row['next_read_only_check'], {'action': 'inspect_staged_update', 'params': {'job_id': job}})
        (backup / staged.RESUME_CLAIM).write_bytes(b'{}')
        row, = self.history(mod='Artifact')['history']
        self.assertEqual(row['blocker'], 'checkpoint_invalidation_failed')
        self.assertEqual(row['resume_blocker'], 'resume_claim_unverifiable')
        self.assertNotIn('resume_job_id', row)

    def test_bad_failure_or_receipt_never_suggests_automatic_recovery(self):
        backup, job = self.add_backup(status='failed')
        error = backup / 'error.json'
        for raw, reason in ((b'{"action":"update_archive","action":"update_archive"}', 'recovery_error_unreadable'),
                            (b'{"action":"update_archive","backup_id":"different"}', 'recovery_error_conflict')):
            with self.subTest(reason=reason):
                error.write_bytes(raw)
                row, = self.history(profile='Test')['history']
                self.assertEqual(row['disposition'], 'manual_review')
                self.assertEqual(row['blocker'], reason)
                self.assertEqual(row['next_read_only_check'], {'action': 'inspect_staged_update', 'params': {'job_id': job}})
        self.jobs._file(job).write_bytes(b'{}')
        page = self.history(profile='Test')
        self.assertEqual(page['history'], [])
        self.assertEqual(page['status'], 'partial')
        self.assertEqual(page['coverage']['unreadable_backups'], 1)
        self.assertIn('mo2_job', page['message'])
        self.assertIn('cannot prove absence', page['scope'])

    def test_retained_original_does_not_hide_disk_refusal(self):
        _, job = self.add_backup(status='failed')
        params = {'profile': 'Test'}
        original = history.search_recovery_history(self.ops, params)
        self.assertEqual(original['history'][0]['disposition'], 'checkpoint_recorded')
        path = self.jobs._file(job)
        raw = json.loads(path.read_bytes())
        raw['outcome']['failure']['reason'] = 'installed_archive_origin_unverified'
        write_json(path, raw)
        self.assertNotIn('reason', self.jobs[job]['failure'])
        for page in (history.search_recovery_history(self.ops, params), self.history(**params)):
            row, = page['history']
            self.assertEqual(row['disposition'], 'manual_review')
            self.assertEqual(row['blocker'], 'installed_archive_origin_unverified')

    def test_page_counts_receipt_and_linked_failure_including_eof(self):
        older, _ = self.add_backup()
        backup, job = self.add_backup(status='failed')
        error = backup / 'error.json'
        write_json(error, dict(action='update_archive', backup_id=backup.name,
                                recovery_details={'checkpoint_invalidation_failed': True}, message='x' * 5000))
        files = [backup / name for name in ('job.json', 'staged-update.json')] * 2
        files.extend((backup / 'before.json', self.jobs._file(job), error))
        cost = sum(p.stat().st_size + 1 for p in files)
        for extra in (-1, 0, 1):
            with self.subTest(extra=extra), patch.object(history, '_READ_LIMIT', cost + extra):
                page = self.history(profile='Test')
                if extra < 0:
                    self.assertEqual(page['history'], [])
                    self.assertEqual(page['coverage']['read_limit_blocked_backup_id'], backup.name)
                else:
                    row, = page['history']
                    self.assertEqual(row['blocker'], 'checkpoint_invalidation_failed')
                    self.assertNotIn('read_limit_blocked_backup_id', page['coverage'])
                final = self.history(**page['next_read_only_check']['params'])
                self.assertEqual([row['backup_id'] for row in final['history']], [older.name])


class CompactTests(TestCase):
    text = replies.ReplyTests.text
    add_backup = fixtures.RecoveryHistoryTests.add_backup
    history = fixtures.RecoveryHistoryTests.history
    action = 'search_recovery_history'

    def setUp(self):
        fixtures.RecoveryHistoryTests.setUp(self)
        self.bridge = Mock()

        def dispatch(action, params, timeout):
            self.assertEqual(action, self.action)
            self.raw = self.history(**params)
            self.bridge.job.return_value = {'job_id': 'read', 'status': 'done', 'action': action, 'result': self.raw}
            return self.raw
        self.bridge.call.side_effect = dispatch

    def test_follow_exact_checks_through_stale_restart_and_mixed_page(self):
        for index in range(5):
            self.add_backup(write_checkpoint=index != 3)
        check = {'action': self.action, 'params': {'profile': 'Test', 'limit': 2, 'compact': True}}
        page = json.loads(self.text('mo2_inspect', check))
        self.assertNotIn('row_next_read_only_check', page)
        self.add_backup()
        stale = json.loads(self.text('mo2_inspect', page['next_read_only_check']))
        self.assertEqual(stale['reason'], 'recovery_cursor_stale_or_mismatched')
        self.assertEqual(stale['next_read_only_check'], check)
        jobs = []
        for page_number in range(3):
            page = json.loads(self.text('mo2_inspect', check))
            raw = deepcopy(self.raw)
            polled = json.loads(self.text('mo2_job', {'job_id': 'read', 'compact': True}))
            self.assertEqual(polled['result'], page)
            self.assertEqual(self.raw, raw)
            self.assertEqual('row_next_read_only_check' in page, page_number != 1)
            template = page.pop('row_next_read_only_check', None)
            for row in page['history']:
                jobs.append(row['job_id'])
                if template:
                    row['next_read_only_check'] = {**template, 'params': {'job_id': row['job_id']}}
            if page_number < 2:
                check = deepcopy(page['next_read_only_check'])
                self.assertIs(page['next_read_only_check']['params'].pop('compact'), True)
                self.assertNotIn('compact', raw['next_read_only_check']['params'])
            self.assertEqual(page, raw)
        self.assertEqual(jobs, [f'update-{i}' for i in range(6, 0, -1)])
        self.assertNotIn('next_read_only_check', page)

    def test_unrelated_checks_and_pending_replies_stay_unchanged(self):
        for follow in (None, {}, {'action': 'inspect_staged_update', 'params': {'job_id': 'x'}},
                       {'tool': 'mo2_job', 'params': {'job_id': 'x'}},
                       {'action': self.action, 'params': None}):
            page = {'history': [], 'next_read_only_check': follow}
            self.assertIs(mcp._read_reply(self.action, page, True), page)
        page = {'pending': True, 'next_read_only_check': {'action': self.action, 'params': {}}}
        self.assertIs(mcp._read_reply(self.action, page, True), page)

    def test_help_bounds_identity_and_followup(self):
        def guidance(action):
            return agent_reads.action_help({'action': action})['guidance']

        for needle in ('compact:true', 'row_next_read_only_check', 'row.job_id', 'mo2_job', 'coverage'):
            self.assertIn(needle, guidance(self.action))
        self.assertIn('eligible_for_resume_review', guidance('inspect_staged_update'))
        for needle in ('original', 'inspect_staged_update', 'profile', 'revision', 'expiry'):
            self.assertIn(needle, guidance('resume_staged_update'))
