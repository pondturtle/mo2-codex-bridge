"""Full and compact saved-state evidence through the real inspection adapter."""
import json
import os
import unittest
from unittest.mock import Mock, patch

import mcp_server
import test_bridge
from mo2_codex_bridge import profile_state_diff as comparison


class CompactSavedProfileTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def inspect(self, **params):
        client = Mock()
        client.call.side_effect = lambda name, p, timeout: self.ops.dispatch(name, p)
        reply = mcp_server.dispatch({'method': 'tools/call', 'params': {'name': 'mo2_inspect', 'arguments': {
            'action': 'profile_state_diff', 'params': params}}}, client)
        self.assertFalse(reply['isError'], reply['content'])
        return json.loads(reply['content'][0]['text'])

    def test_match_omits_hash_work_but_not_evidence_reads(self):
        full = self.inspect()
        self.assertEqual(full, self.inspect(compact=False))
        self.assertEqual(full['status'], 'match')
        with patch.object(comparison, 'digest', side_effect=AssertionError('unneeded hash')), \
                patch.object(comparison, '_saved_observations', wraps=comparison._saved_observations) as reads:
            short = self.inspect(compact=True)
        self.assertEqual(reads.call_count, 2)
        self.assertTrue(short['compact'])
        self.assertEqual(set(short['files']), {'modlist.txt', 'plugins.txt', 'loadorder.txt'})
        for name, row in short['files'].items():
            self.assertEqual(row, {k: v for k, v in full['files'][name].items() if k not in ('sha256', 'format')})
        self.assertEqual(short['profile'], full['profile'])
        self.assertEqual(short['revision'], full['revision'])
        self.assertEqual(self.inspect(**short['next_read_only_check']['params']), full)
        self.assertIn('compact', self.ops.dispatch('action_help', {'action': 'profile_state_diff'})['guidance'])

    def test_differences_keep_exact_counts_bounded_examples_and_live_preconditions(self):
        folder = self.root / 'profile'
        (folder / 'modlist.txt').write_bytes(b'-A\n' + b''.join(f'+Extra{i}\n'.encode() for i in range(60)))
        (folder / 'plugins.txt').write_bytes(b'Child.esp\n')
        (folder / 'loadorder.txt').write_bytes(b'Child.esp\nMaster.esm\n')
        short = self.inspect(compact=True)
        self.assertEqual(short['status'], 'different')
        follow = short['next_read_only_check']
        self.assertEqual(follow, {'action': 'profile_state_diff', 'params': {
            'expected_profile': 'Test', 'expected_revision': short['revision'], 'limit': 50}})
        more = self.inspect(**follow['params'])
        self.assertNotIn('next_read_only_check', more)
        self.assertEqual(len(more['files']['modlist.txt']['examples']), 50)
        self.assertTrue(more['files']['modlist.txt']['examples_truncated'])
        for name, row in short['files'].items():
            complete = more['files'][name]
            self.assertEqual(row['status'], 'different')
            self.assertEqual(row['counts'], complete['counts'])
            self.assertEqual(row['examples'], complete['examples'][:1])
            self.assertEqual(row['examples_truncated'], sum(row['counts'].values()) > 1)
        self.assertEqual(short['files']['modlist.txt']['counts'],
                         {'missing_from_saved': 1, 'saved_only': 60, 'state': 1})
        self.assertEqual(self.inspect(compact=True, limit=3)['files']['modlist.txt']['examples'],
                         more['files']['modlist.txt']['examples'][:3])
        self.organizer.ml.active.remove('A')
        with self.assertRaisesRegex(ValueError, 'state changed'):
            self.ops.dispatch(follow['action'], follow['params'])

    def test_incomplete_preserves_unreadable_reasons_and_known_differences(self):
        (self.root / 'profile' / 'plugins.txt').write_bytes(b'# MO2\n**Bad.esp\n')
        (self.root / 'profile' / 'modlist.txt').write_bytes(b'A\n-B\n')
        for compact in (True, False):
            result = self.inspect(compact=compact)
            self.assertEqual(result['status'], 'inconclusive')
            self.assertEqual(result['files']['plugins.txt']['status'], 'unreadable')
            self.assertTrue(result['files']['plugins.txt']['reason'])
            mods = result['files']['modlist.txt']
            self.assertEqual(mods['counts'], {'state': 1, 'relative_order': 2})
            self.assertEqual((mods if compact else mods['format'])['legacy_unmarked_rows'], 1)
        (self.root / 'profile' / 'plugins.txt').unlink()
        for compact in (True, False):
            result = self.inspect(compact=compact)
            self.assertEqual(list(result['files']), ['modlist.txt', 'plugins.txt', 'loadorder.txt'])
            self.assertIn('missing', result['files']['plugins.txt']['reason'])
            self.assertEqual(result['files']['modlist.txt']['status'], 'different')
        self.ops._priority_index_unverified = True
        short = self.inspect(compact=True)
        self.assertTrue(short['incomplete'])
        self.assertTrue(short['priority_index_unverified'])
        self.assertTrue(short['reason'])
        self.assertEqual(short['files']['loadorder.txt']['status'], 'inconclusive')
        self.assertTrue(short['files']['loadorder.txt']['reason'])
        self.assertEqual(short['files']['modlist.txt']['status'], 'different')

    def test_late_same_length_edit_invalidates_full_and_compact(self):
        path = self.root / 'profile' / 'modlist.txt'
        before = path.read_bytes()
        original = self.ops.snapshot
        for compact in (True, False):
            calls = []
            path.write_bytes(before)

            def mutate(**kwargs):
                view = original(**kwargs)
                calls.append(view['revision'])
                if len(calls) == 2:
                    info = path.stat()
                    path.write_bytes(before.replace(b'+A', b'-A'))
                    os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                return view

            with patch.object(self.ops, 'snapshot', side_effect=mutate):
                report = self.inspect(compact=compact)
            self.assertEqual(report['status'], 'inconclusive')
            self.assertIn('changed', report['files']['modlist.txt']['reason'])

    def test_late_profile_switch_discards_files_and_followup(self):
        original = comparison._saved_observations
        calls = []

        def switch(folder):
            calls.append(folder)
            observed = original(folder)
            if len(calls) == 2:
                self.organizer.profileName = lambda: 'Other'
            return observed

        with patch.object(comparison, '_saved_observations', side_effect=switch):
            report = self.inspect(compact=True)
        self.assertEqual(report['status'], 'inconclusive')
        self.assertEqual(report['files'], {})
        self.assertEqual(report['next_read_only_check'], {'action': 'status', 'params': {'compact': True}})

    def test_invalid_options_refused_before_any_snapshot(self):
        with patch.object(self.ops, 'snapshot', side_effect=AssertionError('unexpected snapshot')):
            for value in (0, 1, 'yes', None, [], {}):
                with self.assertRaisesRegex(ValueError, 'boolean'):
                    self.ops.dispatch('profile_state_diff', {'compact': value})
            with self.assertRaisesRegex(ValueError, 'example limit'):
                self.ops.dispatch('profile_state_diff', {'compact': True, 'limit': True})
