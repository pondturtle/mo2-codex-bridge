"""Fixture-only retry and MCP receipt recovery through the real request entry points."""

import io
import json
import queue
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import client as api
import mcp_server
import test_bridge
import test_client_recovery
from mo2_codex_bridge.common import digest


def tool_call(outer_id, name, arguments):
    return {'jsonrpc': '2.0', 'id': outer_id, 'method': 'tools/call',
            'params': {'name': name, 'arguments': arguments}}


def stdio(client, requests, *, lose_replies=False):
    raw = b''.join(json.dumps(message).encode() + b'\n' for message in requests)
    with io.TextIOWrapper(io.BytesIO(raw)) as source, io.TextIOWrapper(io.BytesIO()) as sink:
        with (patch.object(sys, 'argv', ['mcp_server.py', '--mo2', str(client.mo2)]),
              patch.object(sys, 'stdin', source), patch.object(sys, 'stdout', sink),
              patch.object(mcp_server, 'BridgeClient', return_value=client)):
            mcp_server.main()
        serialized = sink.buffer.getvalue().splitlines()
    if lose_replies:
        # The connector has serialized its replies. The agent receives none of them.
        return []
    return [json.loads(line) for line in serialized]


def response(reply):
    result = reply['result']
    if result['isError']:
        raise AssertionError(result['content'][0]['text'])
    return json.loads(result['content'][0]['text'])


class AcrossConnectionRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_client_recovery.PluginRecoveryTests.setUpClass()

    def setUp(self):
        fixture = test_client_recovery.PluginRecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.owner = fixture.owner
        root = self.owner.data / 'model'
        root.mkdir()
        organizer = test_bridge.Organizer(root)
        mobase = SimpleNamespace(ModState=test_bridge.ModState, PluginState=test_bridge.PluginState, GuessedString=str)
        self.ops = test_bridge.Operations(organizer, mobase, self.owner.data, lambda: None,
                                          wait_until=lambda check, timeout: check())
        self.owner.ops = self.ops
        self.ops.link_job_backup = lambda folder: self.owner.jobs.link_backup(self.owner.active_job, folder)
        self.ops.recovery_job = self.owner.get_job
        self.target = root / 'mods/A/options.ini'
        self.original = b'[Settings]\r\nValue=old\r\n'
        self.target.write_bytes(self.original)
        before = self.ops.snapshot()
        self.parameters = {
            'mod': 'A', 'path': 'options.ini', 'expected_sha256': digest(self.original),
            'text': self.original.decode(), 'expected_profile': before['profile'], 'expected_revision': before['revision'],
        }
        self.client, self.connections = fixture._transport_connections()
        self.session = self.client.mo2 / 'plugins/data/mo2_codex_bridge/session.json'

    def change(self, outer_id, parameters):
        return tool_call(outer_id, 'mo2_change', {'action': 'write_config', 'params': parameters})

    def poll(self, job_id):
        return tool_call('poll-' + job_id, 'mo2_job', {'job_id': job_id})

    def test_completed_python_write_remains_uncertain_when_the_retry_cannot_send(self):
        operation = {**self.parameters, 'text': '[Settings]\r\nValue=new\r\n'}
        job_id = 'known-prior-write'
        with self.connections as connect:
            self.client.submit('write_config', operation, request_id=job_id)
            self.owner.tick()
            self.assertNotEqual(self.target.read_bytes(), self.original)
            original_receipt = self.client.job(job_id)
            self.assertEqual(original_receipt['status'], 'done')
            raw = self.session.read_bytes()
            self.session.unlink()
            transport_calls = connect.call_count
            with self.assertRaises(api.BridgeOperationError) as earlier:
                self.client.submit('write_config', operation, request_id=job_id)
            with self.assertRaises(api.BridgeOperationError) as fresh:
                self.client.submit('write_config', operation)
            self.assertNotIsInstance(fresh.exception, api.BridgePendingError)
            self.assertIsNone(fresh.exception.job_id)
            self.assertFalse(fresh.exception.failure['changes_may_have_occurred'])
            self.assertIsInstance(earlier.exception, api.BridgePendingError)
            self.assertFalse(fresh.exception.failure['attempt_submitted'])
            self.assertEqual(earlier.exception.job_id, job_id)
            self.assertIs(earlier.exception.failure['changes_may_have_occurred'], True)
            self.assertIs(earlier.exception.failure['attempt_sent'], False)
            self.assertEqual(earlier.exception.failure['outcome'], 'unknown')

            parameters = self.owner.data / 'retry-params.json'
            parameters.write_text(json.dumps(operation), encoding='utf-8')
            args = ['client.py', '--mo2', str(self.client.mo2), 'write_config',
                    '--params-file', str(parameters), '--request-id', job_id]
            with patch.object(sys, 'argv', args), patch.object(sys, 'stdout', new_callable=io.StringIO) as stdout:
                self.assertEqual(api.main(), 1)
            self.assertEqual(json.loads(stdout.getvalue())['failure'], earlier.exception.failure)
            self.assertEqual(connect.call_count, transport_calls)
            self.session.write_bytes(raw)
            self.assertEqual(self.client.job(job_id), original_receipt)

    def test_lost_mcp_replies_recover_two_exact_ids_and_replay_after_restart(self):
        first_id, second_id = 'caller-first-write', 'caller-second-write'
        before_files = set((self.ops.data / 'backups').glob('*'))
        dispatch = self.ops.dispatch
        calls = []

        def watch(action, params):
            calls.append((action, params))
            return dispatch(action, params)

        enqueue = self.owner.enqueue

        def finish(request):
            receipt = enqueue(request)
            if receipt['status'] == 'queued':
                self.owner.tick()
            return receipt

        first = self.change('outer-first', {**self.parameters, 'request_id': first_id})
        second = self.change('outer-second', {**self.parameters, 'request_id': second_id})
        with (self.connections, patch.object(self.ops, 'dispatch', side_effect=watch),
              patch.object(self.owner, 'enqueue', side_effect=finish)):
            self.assertEqual(stdio(self.client, [first, second], lose_replies=True), [])
            self.assertEqual(self.target.read_bytes(), self.original)
            self.assertEqual(calls, [('write_config', self.parameters)] * 2)
            after_files = set((self.ops.data / 'backups').glob('*'))
            self.assertEqual(len(after_files - before_files), 2)

            # Reopen the job store from disk and start a new MCP connector from the same
            # disposable session. Only the keys the caller kept before sending are used.
            self.owner.jobs = {}
            self.owner.pending = queue.Queue(maxsize=64)
            reconnected = api.BridgeClient(self.client.mo2)
            first_job, second_job = [response(envelope) for envelope in
                                     stdio(reconnected, [self.poll(first_id), self.poll(second_id)])]
            self.assertEqual([job['job_id'] for job in (first_job, second_job)], [first_id, second_id])
            self.assertTrue(all(job['status'] == 'done' for job in (first_job, second_job)))
            self.assertEqual(first_job['result']['sha256'], second_job['result']['sha256'])
            self.assertNotEqual(first_job['result']['backup_id'], second_job['result']['backup_id'])

            same = self.change('outer-new-retry', first['params']['arguments']['params'])
            changed = self.change('outer-changed-approval', {
                **self.parameters, 'request_id': first_id, 'expected_revision': 'a-different-approved-revision',
            })
            replay, mismatch = stdio(reconnected, [same, changed])
            self.assertEqual(response(replay), first_job['result'])
            self.assertTrue(mismatch['result']['isError'])
            failure = json.loads(mismatch['result']['content'][0]['text'])
            self.assertEqual(failure['job_id'], first_id)
            self.assertIn('already belongs to another operation', failure['message'])
            self.assertEqual(calls, [('write_config', self.parameters)] * 2)
            self.assertEqual(set((self.ops.data / 'backups').glob('*')), after_files)

            legacy = self.change(first['id'], self.parameters)
            self.assertNotIn(response(stdio(reconnected, [legacy])[0])['backup_id'],
                             {first_job['result']['backup_id'], second_job['result']['backup_id']})
            self.assertEqual(calls, [('write_config', self.parameters)] * 3)


class OptionalMCPRequestIdTests(unittest.TestCase):
    def test_only_write_tools_accept_a_valid_optional_request_id(self):
        client = Mock()
        invalid = [None, '', '---', 'has space', 'a' * 81, True, '\u2603']
        for value in invalid:
            with self.subTest(value=value):
                with self.assertRaises(mcp_server.RPCError) as error:
                    mcp_server.dispatch(tool_call('outer', 'mo2_change', {
                        'action': 'installer_choose', 'params': {'request_id': value},
                    }), client)
                self.assertEqual(error.exception.code, -32602)
        with self.assertRaises(mcp_server.RPCError):
            mcp_server.dispatch(tool_call('outer', 'mo2_inspect', {
                'action': 'snapshot', 'params': {'request_id': 'caller-id'},
            }), client)
        client.call.assert_not_called()

    def test_installer_choice_passes_only_the_choice_parameters_to_the_bridge(self):
        params = {'dialog_id': 'fixture-dialog', 'dialog_revision': 'fixture-revision', 'control_id': 'fixture-control'}
        client = Mock()
        client.call.return_value = {'selected': True}
        message = tool_call('outer', 'mo2_change', {
            'action': 'installer_choose', 'params': {**params, 'request_id': 'caller-id'},
        })
        result = mcp_server.dispatch(message, client)
        self.assertIs(result['isError'], False)
        client.call.assert_called_once_with('installer_choose', params, timeout=10, request_id='caller-id')
        self.assertEqual(message['params']['arguments']['params']['request_id'], 'caller-id')
