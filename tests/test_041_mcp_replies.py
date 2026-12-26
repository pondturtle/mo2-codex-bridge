"""MCP compact output must preserve evidence, inputs and stored read receipts."""
from copy import deepcopy
import io
import json
import sys
import unittest
from unittest.mock import Mock, patch

import client
import mcp_server as mcp


class ReplyTests(unittest.TestCase):
    def setUp(self):
        self.bridge = Mock()
        self.capabilities = {'bridge_version': mcp.VERSION, 'read_actions': sorted(mcp.READ),
                             'write_actions': sorted(mcp.WRITE), 'job_retention': {'seconds': 123}}
        self.page = {'scope': 'scan scope', 'mod': 'Ž', 'conflicts': [
            {'path': 'a.dds', 'scope': 'origins', 'current_winner': 'A', 'relationship': 'wins'},
            {'path': 'b.ini', 'scope': 'origins', 'current_winner': None, 'relationship': 'unknown',
             'reason': 'path mismatch', 'origins_in_priority_order': ['B', 'A', 'B']}],
            'uninspected': [{'path': 'c.esp', 'reason': 'unavailable'}], 'uninspected_truncated': True,
            'next_read_only_check': {'action': 'mod_conflicts', 'params': {'offset': 3, 'scan_id': 'a' * 32}}}

    def text(self, tool, args, *, error=False):
        before = deepcopy(args)
        response = mcp.dispatch({'method': 'tools/call', 'params': {'name': tool, 'arguments': args}}, self.bridge)
        self.assertEqual(args, before)
        self.assertIs(response['isError'], error, response)
        return response['content'][0]['text']

    def inspect(self, action, **params):
        return json.loads(self.text('mo2_inspect', {'action': action, 'params': params}))

    def test_stdio_rejects_duplicate_compact_options_and_nonfinite_numbers_before_submission(self):
        requests = [b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"mo2_inspect",'
                    b'"arguments":{"action":"api_capabilities","params":{' + options + b'}}}}'
                    for options in (b'"compact":true,"compact":false', b'"compact":NaN')]
        with (io.TextIOWrapper(io.BytesIO(b'\n'.join(requests))) as source, io.TextIOWrapper(io.BytesIO()) as sink,
              patch.object(sys, 'stdin', source), patch.object(sys, 'stdout', sink),
              patch.object(sys, 'argv', ['mcp_server.py']), patch.object(mcp, 'BridgeClient', return_value=self.bridge)):
            mcp.main()
            codes = [json.loads(line)['error']['code'] for line in sink.buffer.getvalue().splitlines()]
        self.assertEqual(codes, [-32600, -32700])
        self.bridge.call.assert_not_called()

    def test_tight_json_preserves_unicode_numbers_and_verbatim_plain_failures(self):
        evidence = {'message': 'Žluťoučký, : 🐢\n  ', 'values': [1e-12, -0.0, False, None], 'job_id': 'abc'}
        self.bridge.call.return_value = evidence
        args = {'action': 'status'}
        self.assertEqual(self.text('mo2_inspect', args), json.dumps(evidence, ensure_ascii=False, separators=(',', ':')))
        failure = client.BridgePendingError({**evidence, 'pending': True, 'changes_may_have_occurred': True})
        self.bridge.call.side_effect = failure
        self.assertEqual(self.text('mo2_inspect', args, error=True),
                         json.dumps(client.failure_details(failure), ensure_ascii=False, separators=(',', ':')))
        self.bridge.call.side_effect = ValueError('{"text": "retain, : spaces"}')
        self.assertEqual(self.text('mo2_inspect', args, error=True), '{"text": "retain, : spaces"}')

    def test_compact_is_explicit_local_boolean_and_leaves_other_parameters_alone(self):
        schema = {t['name']: t['inputSchema'] for t in mcp.dispatch({'method': 'tools/list'}, None)['tools']}
        self.assertEqual(schema['mo2_job']['properties']['compact']['type'], 'boolean')
        self.assertNotIn('compact', schema['mo2_job']['required'])
        for bad in (1, 'true', [], None):
            for action in ('api_capabilities', 'mod_conflicts'):
                with self.subTest(bad=bad, action=action):
                    self.assertIn('boolean', self.text('mo2_inspect', {'action': action, 'params': {'compact': bad}},
                                                      error=True))
            with self.assertRaisesRegex(mcp.RPCError, 'boolean'):
                self.text('mo2_job', {'job_id': 'abc', 'compact': bad})
        self.bridge.call.assert_not_called()
        self.bridge.job.assert_not_called()
        self.bridge.call.return_value = {'revision': 'v'}
        self.inspect('snapshot', compact=True)
        self.bridge.call.assert_called_once_with('snapshot', {'compact': True}, timeout=10)

    def test_matched_capabilities_reconstruct_from_advertised_actions_only_on_opt_in(self):
        self.bridge.call.return_value = self.capabilities
        full = self.inspect('api_capabilities')
        self.assertEqual(self.inspect('api_capabilities', compact=False), full)
        small = self.inspect('api_capabilities', compact=True)
        self.bridge.call.assert_called_with('api_capabilities', {}, timeout=10)
        options = small['connector_health']
        self.assertNotIn('connector_actions', options)
        self.assertEqual(options['status'], 'match')
        options['connector_actions'] = {'read': small['read_actions'], 'write': small['write_actions']}
        self.assertEqual(small, full)

    def test_reconnect_mismatch_incomplete_and_duplicate_lists_keep_both_sides(self):
        for change in ({'bridge_version': '0.0.1'}, {'bridge_version': None}, {'read_actions': ['other']},
                       {'write_actions': [False]}, {'write_actions': None}, {'read_actions': mcp.READ + ['status']}):
            with self.subTest(change=change):
                self.bridge.call.return_value = {**self.capabilities, **change}
                full = self.inspect('api_capabilities')
                self.assertEqual(self.inspect('api_capabilities', compact=True), full)
                self.assertIn('connector_actions', full['connector_health'])

    def test_conflict_projection_preserves_unknown_winners_warnings_and_continuation(self):
        self.bridge.call.return_value = deepcopy(self.page)
        small = self.inspect('mod_conflicts', mod='Ž', compact=True)
        self.bridge.call.assert_called_once_with('mod_conflicts', {'mod': 'Ž'}, timeout=10)
        self.assertEqual(self.inspect('mod_conflicts', mod='Ž'), self.page)
        self.assertEqual(self.inspect('mod_conflicts', mod='Ž', compact=False), self.page)
        scope = small.pop('origin_scope')
        for row in small['conflicts']:
            self.assertNotIn('scope', row)
            row['scope'] = scope
        self.assertEqual(small, self.page)

    def test_mixed_missing_and_unrecognized_scopes_do_not_inherit_or_overwrite(self):
        for other in (None, {}, {'scope': 'different'}, {'scope': ['origins']}):
            page = {**self.page, 'conflicts': [*self.page['conflicts'], other]}
            self.bridge.call.return_value = page
            self.assertEqual(self.inspect('mod_conflicts', compact=True), page)
        for override in ({'origin_scope': 'reserved'}, {'conflicts': []}, {'conflicts': [None]},
                         {'conflicts': [{'scope': None}]}, {'pending': True}):
            self.bridge.call.return_value = {**self.page, **override}
            self.assertEqual(self.inspect('mod_conflicts', compact=True), self.bridge.call.return_value)

    def test_completed_exact_job_projects_like_direct_read_without_changing_replay(self):
        for action, value in (('api_capabilities', self.capabilities), ('mod_conflicts', self.page)):
            self.bridge.call.return_value = {'pending': True, 'job_id': 'abc'}
            self.assertEqual(self.inspect(action, compact=True), self.bridge.call.return_value)
            self.bridge.call.return_value = value
            job = {'action': action, 'job_id': 'abc', 'status': 'done', 'result': deepcopy(value)}
            self.bridge.job.return_value = job
            for compact in (True, False):
                expected = self.inspect(action, compact=compact)
                args = {'job_id': 'abc', 'compact': True} if compact else {'job_id': 'abc'}
                self.assertEqual(json.loads(self.text('mo2_job', args)), {**job, 'result': expected})
                self.bridge.job.assert_called_with('abc')
                self.assertEqual(job['result'], value)
            for change in ({'job_id': 'other'}, {'status': 'running'}, {'status': 'failed'}, {'action': 'status'}):
                self.bridge.job.return_value = {**job, **change}
                # Direct lookup has no expected action. Mismatched identity
                # and unfinished or failed replies carrying a result are invalid.
                invalid = 'action' not in change
                result = json.loads(self.text('mo2_job', {'job_id': 'abc', 'compact': True}, error=invalid))
                if invalid:
                    self.assertEqual(result['job_id'], 'abc')
                    self.assertTrue(result['pending'])
                    self.assertNotIn('result', result)
                else:
                    self.assertEqual(result, self.bridge.job.return_value)

