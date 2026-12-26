"""Validate connector responses independently of transport and live MO2."""
from copy import deepcopy
import io
import json
import unittest
from unittest.mock import Mock, call, patch

import client
import mcp_server as mcp
import test_client_recovery as recovery


JOB = 'requested-53'
ACTION = 'set_mod_active'
DONE = {'job_id': JOB, 'action': ACTION, 'status': 'done', 'result': {'enabled': True}}


def dispatch(bridge, name, **args):
    reply = mcp.dispatch({'method': 'tools/call', 'params': {'name': name, 'arguments': args}}, bridge)
    return reply['isError'], json.loads(reply['content'][0]['text'])


def transport(reply):
    bridge = client.BridgeClient('offline-fixture')
    bridge.request = Mock(side_effect=lambda route, body=None: {'job_id': JOB} if route == '/rpc' else reply)
    return bridge


class JobEnvelopeTests(unittest.TestCase):
    def assert_unresolved(self, error):
        self.assertEqual(error['job_id'], JOB)
        self.assertIs(error['pending'], True)
        self.assertIs(error['changes_may_have_occurred'], True)
        self.assertEqual(error.get('outcome'), 'unknown')
        self.assertNotIn('foreign', json.dumps(error))
        self.assertNotIn('result', error)

    def test_bad_envelopes_never_expose_another_outcome(self):
        base = {'job_id': JOB}
        for payload in [
                None, [], {}, dict(DONE, job_id='foreign'), dict(DONE, action=None),
                dict(DONE, action=''), dict(DONE, completion={'requested': 'foreign'}),
                dict(DONE, status='stale'), dict(DONE, status='running'), dict(DONE, status='queued'),
                dict(DONE, pending=True), dict(DONE, result=None), dict(DONE, result='foreign'),
                dict(DONE, recovery_required=True), dict(DONE, failure={'message': 'foreign'}),
                dict(base, status='done'), dict(base, status='failed'), dict(base, status='failed', failure=[]),
                dict(base, status='failed', failure={'job_id': 'foreign', 'message': 'foreign'}),
                dict(base, status='unknown'), dict(base, status='unknown', pending=True),
                dict(base, status='unknown', pending=False, recovery_required=True),
                dict(base, status='unknown', pending=True, recovery_required=1),
                dict(base, status='unknown', pending=True, recovery_required=True, result={'other': 'foreign'}),
                {'status': 'done', 'result': {'value': 'foreign'}}]:
            with self.subTest(reply=payload):
                for compact in (False, True):
                    bridge = transport(payload)
                    failed, info = dispatch(bridge, 'mo2_job', job_id=JOB, compact=compact)
                    self.assertTrue(failed)
                    self.assert_unresolved(info)
                    bridge.request.assert_called_once_with('/jobs/' + JOB)
                bridge = transport(payload)
                with self.assertRaises(client.BridgePendingError) as caught:
                    bridge.call(ACTION, {}, request_id=JOB)
                self.assert_unresolved(caught.exception.failure)
                self.assertEqual([x.args[0] for x in bridge.request.call_args_list], ['/rpc', '/jobs/' + JOB])

    def test_cli_client_and_custom_mcp_adapter_both_validate(self):
        wrong = dict(DONE, job_id='foreign')
        with self.assertRaises(client.BridgePendingError) as caught:
            transport(wrong).job(JOB)
        self.assert_unresolved(caught.exception.failure)
        adapter = Mock()
        adapter.job.return_value = wrong
        failed, detail = dispatch(adapter, 'mo2_job', job_id=JOB)
        self.assertTrue(failed)
        self.assert_unresolved(detail)
        adapter.call.assert_not_called()

    def test_duplicate_identity_cannot_hide_a_different_job(self):
        fixture = recovery.ClientLocalPreflightTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture._valid_session()
        raw = b'{"job_id":"foreign","job_id":"requested-53","status":"done","result":{}}'
        with patch('client.urllib.request.build_opener') as opener:
            opener.return_value.open.return_value = io.BytesIO(raw)
            with self.assertRaises(client.BridgePendingError) as caught:
                fixture.client.job(JOB)
            opener.return_value.open.assert_called_once()
        self.assertEqual(caught.exception.job_id, JOB)
        self.assertTrue(caught.exception.failure['pending'])
        self.assertNotIn('foreign', str(caught.exception))

    def test_automatic_poll_binds_action_and_reports_original_id_without_replay(self):
        for receipt in [dict(DONE, action='foreign'), dict(DONE, action='rename_mod'),
                        dict(DONE, result={'job_id': 'foreign'}),
                        dict(job_id=JOB, status='running', action='status'),
                        dict(job_id=JOB, status='failed', action='rename_mod', error='foreign'),
                        dict(job_id=JOB, status='running', action='rename_mod',
                             recovery_required=True, message='foreign'),
                        dict(job_id=JOB, status='unknown', action='rename_mod', pending=True,
                             recovery_required=True, message='foreign')]:
            with self.subTest(receipt=receipt):
                bridge = transport(receipt)
                error, detail = dispatch(bridge, 'mo2_change', action=ACTION,
                                         params={'request_id': JOB, 'expected_profile': 'offline',
                                                 'expected_revision': 'observed'})
                self.assertTrue(error)
                self.assert_unresolved(detail)
                self.assertEqual(detail['action'], ACTION)
                self.assertEqual(bridge.request.call_count, 2)

    def test_legacy_and_active_receipts_survive_fresh_lookup(self):
        for receipt in [DONE, dict(job_id=JOB, status='queued'), dict(job_id=JOB, status='running'),
                        dict(job_id=JOB, status='done', result={'legacy': True}),
                        dict(job_id=JOB, status='failed', error='legacy failure'),
                        dict(job_id=JOB, status='failed', failure={'message': 'failed', 'job_id': JOB}),
                        dict(job_id=JOB, action='inspect_staged_update', status='done',
                             result={'job_id': 'original-install'}),
                        dict(job_id=JOB, status='unknown', pending=True, recovery_required=True)]:
            copy = deepcopy(receipt)
            for compact in (False, True):
                with self.subTest(receipt=receipt, compact=compact):
                    self.assertEqual(dispatch(transport(receipt), 'mo2_job', job_id=JOB, compact=compact),
                                     (False, receipt))
                    self.assertEqual(copy, receipt)
        legacy = dict(job_id=JOB, status='done', result={'saved': True})
        self.assertEqual(transport(legacy).call(ACTION, request_id=JOB), legacy['result'])
        with self.assertRaises(client.BridgeOperationError) as failed:
            transport(dict(job_id=JOB, status='failed', error='legacy failure')).call(ACTION, request_id=JOB)
        self.assertIs(failed.exception.failure['pending'], False)

    def test_recovery_or_mismatched_running_action_never_drives_installer(self):
        for receipt in [dict(job_id=JOB, status='unknown', pending=True, recovery_required=True, backup_id='known'),
                        dict(job_id=JOB, action='status', status='running')]:
            bridge = transport(receipt)
            bridge.advance_quick_install = Mock()
            with self.assertRaises(client.BridgePendingError) as caught:
                bridge.call('install_archive', {'name': 'fixture'}, request_id=JOB)
            self.assertEqual(caught.exception.job_id, JOB)
            if 'backup_id' in receipt:
                self.assertEqual(caught.exception.backup_id, 'known')
                self.assertIs(caught.exception.failure['recovery_required'], True)
            bridge.advance_quick_install.assert_not_called()
            self.assertEqual(bridge.request.call_count, 2)

    def test_wrong_installer_status_action_cannot_trigger_choice(self):
        dialog = {'installer_open': True, 'title': 'Quick Install', 'install_job_id': JOB,
                  'controls': [{'name': 'nameCombo', 'value': 'fixture'},
                               {'name': 'okBtn', 'id': 'ok', 'enabled': True}],
                  'dialog_id': 'dialog', 'dialog_revision': 'rev'}
        bridge = transport(dict(DONE, action='status', result=dialog))
        bridge.submit = Mock(return_value={'job_id': JOB})
        with self.assertRaises(client.BridgePendingError):
            bridge.advance_quick_install('fixture', install_job_id=JOB)
        self.assertEqual(bridge.submit.call_args_list, [call('installer_state')])


class DiscoveryTests(unittest.TestCase):
    def test_duplicate_actions_never_report_match_or_elide_lists(self):
        clean = dict(bridge_version=mcp.VERSION, read_actions=list(mcp.READ), write_actions=list(mcp.WRITE))
        for compact in (True, False):
            for key in ('read_actions', 'write_actions'):
                claimed = dict(clean, **{key: clean[key] + clean[key][:1]})
                health = mcp._capabilities_with_connector(claimed, compact)['connector_health']
                self.assertEqual(health['status'], 'unknown')
                self.assertIsNone(health['action_differences'])
                self.assertIn('connector_actions', health)
                self.assertIn('duplicate', health['message'].lower())
            self.assertEqual(mcp._capabilities_with_connector(clean, compact)['connector_health']['status'], 'match')

    def test_distinct_local_hints_without_submission(self):
        adapter = Mock()
        for tool, action, hint in [('mo2_inspect', ACTION, 'mo2_change'), ('mo2_change', 'status', 'mo2_inspect'),
                                   ('mo2_inspect', 'unavailable', 'api_capabilities'),
                                   ('mo2_change', 'unavailable', 'api_capabilities'),
                                   ('mo2_inspect', 'preview_recovery_cleanup', 'recovery_storage'),
                                   ('mo2_change', 'preview_recovery_cleanup', 'recovery_storage')]:
            with self.subTest(tool=tool, action=action):
                with self.assertRaisesRegex(mcp.RPCError, hint) as caught:
                    dispatch(adapter, tool, action=action, params={})
                self.assertEqual(caught.exception.code, -32602)
        self.assertEqual(adapter.mock_calls, [])
