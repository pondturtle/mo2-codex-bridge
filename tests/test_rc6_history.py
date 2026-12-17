"""Recovery records share one bounded reader. Only the MCP copy may share row checks."""

from contextlib import nullcontext
from copy import deepcopy
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import mcp_server as mcp
from mo2_codex_bridge import recovery_history as history, staged_recovery as staged
from mo2_codex_bridge.job_store import JobStore
import test_028_resume_claim as claims
import test_030_recovery_history_cursor as cursors
import test_041_mcp_replies as replies
import test_operation_fixes as fixtures
import test_staged_update_checkpoint as checkpoints


class HistoryRecordTests(TestCase):
    setUp = cursors.RecoveryHistoryCursorTests.setUp
    add_backup = cursors.RecoveryHistoryCursorTests.add_backup
    history = cursors.RecoveryHistoryCursorTests.history
    cost = cursors.RecoveryHistoryCursorTests.cost
    follow = cursors.RecoveryHistoryCursorTests.follow
    cursor = cursors.RecoveryHistoryCursorTests.cursor

    def test_strict_json_size_and_link_rules_for_both_callers(self):
        path = self.root / 'job.json'
        cap = staged._DOCUMENTS[path.name]
        raw = b'{}'.ljust(cap)
        path.write_bytes(raw)
        self.assertEqual(staged._read_document(self.root, path.name), ({}, raw))
        self.assertEqual(history._read_record(self.root, path.name, [cap + 1]), {})

        def both_refuse():
            with self.assertRaises(ValueError):
                staged._read_document(self.root, path.name)
            with self.assertRaises(ValueError):
                history._read_record(self.root, path.name, [cap + 2])

        for data in (raw + b' ', b'[]', b'{"a":{"b":1,"b":2}}', b'{"a":"\xff"}'):
            path.write_bytes(data)
            both_refuse()
        path.write_bytes(b'{}')
        # Model a multiple-link file even on systems that disallow creating hard links.
        info = Mock(st_mode=path.stat().st_mode, st_file_attributes=0, st_nlink=2)
        with patch.object(type(path), 'lstat', return_value=info):
            both_refuse()

    def test_failed_or_short_reads_still_consume_the_requested_bytes(self):
        for failure in (None, OSError('fixture')):
            stream = Mock()
            stream.read.side_effect = failure
            stream.read.return_value = b'{}'
            budget = [101]
            with (patch.object(staged, '_stable_read', return_value=nullcontext((stream, 100))),
                  self.assertRaises(OSError if failure else ValueError)):
                history._read_record(self.root, 'job.json', budget)
            stream.read.assert_called_once_with(101)
            self.assertEqual(budget, [0])

    def test_nested_exhaustion_blocks_oversized_row_once_and_continues_to_older_history(self):
        old, _ = self.add_backup()
        new, _ = self.add_backup()
        (new / staged.RESUME_CLAIM).write_bytes(b'{}'.ljust(4096))
        with patch.object(history, '_READ_LIMIT', max(self.cost(old), self.cost(new))):
            page = self.history(mod='Artifact')
            self.assertEqual(page['status'], 'partial')
            self.assertEqual(page['history'], [])
            self.assertEqual(page['coverage']['read_limit_blocked_backup_id'], new.name)
            final = self.follow(page)
        self.assertEqual([row['backup_id'] for row in final['history']], [old.name])
        self.assertIsNone(final['next_cursor'])

    def test_invalid_claim_is_charged_and_interrupted_row_is_retried_on_fresh_page(self):
        old, _ = self.add_backup()
        claim = old / staged.RESUME_CLAIM
        claim.write_bytes(b'{"x":0,"x":1}'.ljust(4096))
        new, _ = self.add_backup()
        exact = self.cost(old) + claim.stat().st_size + 1
        with patch.object(history, '_READ_LIMIT', exact):
            page = self.history(mod='Artifact')
            self.assertEqual([row['backup_id'] for row in page['history']], [new.name])
            self.assertTrue(page['coverage']['read_limit_reached'])
            self.assertNotIn('read_limit_blocked_backup_id', page['coverage'])
            final = self.follow(page)
        row, = final['history']
        self.assertEqual(row['backup_id'], old.name)
        self.assertEqual(row['blocker'], 'resume_claim_unverifiable')
        self.assertIsNone(final['next_cursor'])


class ClaimBudgetTests(fixtures.OperationFixture):
    make_plain_archive = claims.StagedResumeExpiryTests.make_plain_archive
    interrupted_stage = claims.StagedResumeExpiryTests.interrupted_stage
    restart_receipts = claims.StagedResumeExpiryTests.restart_receipts
    preview = claims.StagedResumeExpiryTests.preview
    request = claims.StagedResumeExpiryTests.request
    assert_no_activation = claims.StagedResumeExpiryTests.assert_no_activation
    expire_claim = claims.StagedResumeExpiryTests.expire_claim

    def test_expired_then_completed_chain_charges_every_link_journal_and_checkpoint(self):
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.make_plain_archive()
        expired = self.expire_claim(self.interrupted_stage())
        self.restart_receipts()
        result = self.request(self.preview(), request_id='resume-fresh')
        self.restart_receipts()
        completed = self.original_backup.parent / result['backup_id']
        records = [self.original_backup / staged.RESUME_CLAIM, self.original_backup / 'staged-update.json',
                   expired / 'job.json', expired / staged.RESUME_JOURNAL, expired / staged.RESUME_CLAIM,
                   completed / 'job.json', completed / staged.RESUME_JOURNAL]
        for backup in (expired, completed):
            records.append(self.store._file(json.loads((backup / 'job.json').read_bytes())['job_id']))
        cost = sum(path.stat().st_size + 1 for path in records)
        self.ops.recovery_job = self.store.cached_for_recovery
        args = self.ops, self.original_backup, checkpoints.JOB_ID
        with self.assertRaises(history._ReadLimitReached):
            staged.staged_resume_outcome(*args, budget=[cost - 1])
        budget = [cost]
        self.assertEqual(staged.staged_resume_outcome(*args, budget=budget)['status'], 'completed')
        self.assertEqual(budget, [0])
        self.assertEqual(self.preview()['status'], 'completed')


class CompactHistoryTests(TestCase):
    text = replies.ReplyTests.text
    inspect = replies.ReplyTests.inspect
    action = 'search_recovery_history'

    def setUp(self):
        self.bridge = Mock()
        self.page = {'status': 'partial', 'coverage': {'read_limit_reached': True}, 'scope': 'Ž',
                     'next_read_only_check': {'action': self.action, 'params': {'cursor': 'next'}},
                     'history': [{'job_id': key, 'blocker': 'review', 'warnings': ['!'], 'unknown': None,
                                  'next_read_only_check': {'tool': 'mo2_job', 'params': {'job_id': key}}}
                                 for key in ('a', 'b')]}

    def test_only_opted_in_replies_share_exact_checks_and_reconstruct_both_direct_and_job_results(self):
        for target in ({'tool': 'mo2_job'}, {'action': 'inspect_staged_update'}):
            for row in self.page['history']:
                row['next_read_only_check'] = {**target, 'params': {'job_id': row['job_id']}}
            job = {'action': self.action, 'job_id': 'read', 'status': 'done', 'result': self.page}
            self.bridge.job.return_value = deepcopy(job)
            self.bridge.call.return_value = deepcopy(self.page)
            small = self.inspect(self.action, profile='Test', compact=True)
            self.bridge.call.assert_called_with(self.action, {'profile': 'Test'}, timeout=10)
            self.assertLess(len(mcp._reply_text(small).encode()), len(mcp._reply_text(self.page).encode()))
            self.assertEqual(json.loads(self.text('mo2_job', {'job_id': 'read', 'compact': True})),
                             {**job, 'result': small})
            self.assertEqual(self.inspect(self.action, profile='Test'), self.page)
            self.assertEqual(self.inspect(self.action, profile='Test', compact=False), self.page)
            self.assertEqual(json.loads(self.text('mo2_job', {'job_id': 'read'})), job)
            template = small.pop('row_next_read_only_check')
            self.assertEqual(template, {**target, 'params': {'job_id': 'row.job_id'}})
            for row in small['history']:
                self.assertNotIn('next_read_only_check', row)
                row['next_read_only_check'] = {**template, 'params': {'job_id': row['job_id']}}
            self.assertIs(small['next_read_only_check']['params'].pop('compact'), True)
            self.assertEqual(small, self.page)

    def test_invalid_opt_in_never_dispatches_and_ambiguous_pages_stay_verbatim(self):
        self.assertIn('boolean', self.text('mo2_inspect', {'action': self.action, 'params': {'compact': 1}},
                                          error=True))
        self.bridge.call.assert_not_called()
        a, b = self.page['history']
        check = b['next_read_only_check']
        mixed = {'action': 'inspect_staged_update', 'params': check['params']}
        for alternate in (None, {'job_id': 'b'}, {**b, 'job_id': 'other'}, {**b, 'next_read_only_check': mixed},
                          {**b, 'next_read_only_check': {**check, 'future': True}}):
            page = {**self.page, 'history': [a, alternate]}
            self.assert_page_only(page)
        pending = {**self.page, 'pending': True}
        self.assertIs(mcp._read_reply(self.action, pending, True), pending)
        for override in ({'row_next_read_only_check': 'reserved'}, {'history': [a]}):
            self.assert_page_only({**self.page, **override})

    def assert_page_only(self, page):
        expected = deepcopy(page)
        expected['next_read_only_check']['params']['compact'] = True
        self.assertEqual(mcp._read_reply(self.action, page, True), expected)
        self.assertNotIn('compact', page['next_read_only_check']['params'])
        page.pop('next_read_only_check')
        self.assertIs(mcp._read_reply(self.action, page, True), page)
