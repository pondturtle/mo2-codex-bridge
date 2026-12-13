"""Recovery tests use fake requests and extracted plugin methods, never live MO2."""
import ast
import importlib.util
import io
import json
import os
import queue
import subprocess
import sys
import tempfile
import time
import types
import unittest
import urllib.error
import uuid
from pathlib import Path
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from client import BridgeClient, BridgeHTTPError, BridgeOperationError, BridgePendingError
import mcp_server


class ClientLocalPreflightTests(unittest.TestCase):
    def setUp(self):
        fixture = tempfile.TemporaryDirectory(prefix='mo2-client-fixture-')
        self.addCleanup(fixture.cleanup)
        self.client = BridgeClient(fixture.name)
        self.session = Path(fixture.name) / 'plugins/data/mo2_codex_bridge/session.json'
        self.session.parent.mkdir(parents=True)

    def _valid_session(self):
        self.session.write_text(json.dumps({
            'host': '127.0.0.1', 'port': 12345, 'token': 'fixture-bearer-token',
            'mo2_path': str(self.client.mo2),
        }), encoding='utf-8')

    def _assert_not_submitted(self, failure):
        self.assertNotIsInstance(failure, BridgePendingError)
        self.assertEqual(failure.failure['phase'], 'preflight')
        self.assertFalse(failure.failure['pending'])
        self.assertFalse(failure.failure['changes_may_have_occurred'])
        self.assertIs(failure.failure['attempt_sent'], False)
        self.assertIs(failure.failure['attempt_submitted'], False)
        self.assertIsNone(failure.job_id)
        self.assertNotIn('Query this job ID', str(failure))

    def _response_socket(self, response):
        sock = Mock()
        sock.makefile.return_value = io.BytesIO(response)
        return sock

    def test_closed_mo2_rejects_write_before_transmission(self):
        with patch('client.urllib.request.build_opener') as opener:
            with self.assertRaisesRegex(BridgeOperationError, 'bridge is offline') as raised:
                self.client.call('set_mod_active', {})
        self._assert_not_submitted(raised.exception)
        opener.assert_not_called()

    def test_invalid_session_rejects_write_before_transmission(self):
        invalid = (
            ('malformed JSON', '{'),
            ('non-object JSON', '[]'),
            ('wrong host', '{"host":"127.0.0.2","port":12345,"token":"fixture-token"}'),
            ('boolean port', '{"host":"127.0.0.1","port":true,"token":"fixture-token"}'),
            ('missing token', '{"host":"127.0.0.1","port":12345}'),
            ('empty token', '{"host":"127.0.0.1","port":12345,"token":""}'),
            ('non-ASCII token', json.dumps({'host': '127.0.0.1', 'port': 12345, 'token': '\u2603'})),
            ('injected header', json.dumps({'host': '127.0.0.1', 'port': 12345, 'token': 'x\r\nX-Test: test'})),
        )
        for reason, raw in invalid:
            with self.subTest(reason=reason):
                self.session.write_text(raw, encoding='utf-8')
                with patch('client.urllib.request.build_opener') as opener:
                    with self.assertRaisesRegex(BridgeOperationError, 'Invalid local bridge session') as raised:
                        self.client.submit('hide_file', {})
                self._assert_not_submitted(raised.exception)
                opener.assert_not_called()

    def test_locally_invalid_request_payload_is_not_submitted(self):
        self._valid_session()
        with patch('client.urllib.request.build_opener') as opener:
            with self.assertRaises(BridgeOperationError) as raised:
                self.client.submit('write_config', {'text': object()})
        self._assert_not_submitted(raised.exception)
        opener.assert_not_called()

    def test_bad_session_or_payload_cannot_disprove_an_earlier_supplied_id(self):
        for raw, params in ((None, {}), ('{', {}), ('valid', {'text': object()})):
            with self.subTest(raw=raw):
                if raw == 'valid':
                    self._valid_session()
                elif raw is not None:
                    self.session.write_text(raw, encoding='utf-8')
                with patch('client.urllib.request.build_opener') as opener:
                    with self.assertRaises(BridgePendingError) as raised:
                        self.client.submit('write_config', params, request_id='earlier-receipt')
                self.assertEqual(raised.exception.job_id, 'earlier-receipt')
                failure = raised.exception.failure
                self.assertEqual(failure['phase'], 'preflight')
                self.assertEqual(failure['outcome'], 'unknown')
                self.assertIs(failure['pending'], True)
                self.assertIs(failure['changes_may_have_occurred'], True)
                self.assertIs(failure['attempt_sent'], False)
                self.assertIs(failure['attempt_submitted'], False)
                self.assertEqual(failure['next_read_only_check'], {
                    'tool': 'mo2_job', 'params': {'job_id': 'earlier-receipt'},
                })
                opener.assert_not_called()

    def test_mcp_returns_definite_offline_failure_for_write(self):
        with patch('client.urllib.request.build_opener') as opener:
            reply = mcp_server.dispatch({'method': 'tools/call', 'params': {
                'name': 'mo2_change', 'arguments': {
                    'action': 'hide_file',
                    'params': {'expected_profile': 'Fixture', 'expected_revision': 'fixture-revision'},
                },
            }}, self.client)
        self.assertTrue(reply['isError'])
        failure = json.loads(reply['content'][0]['text'])
        self.assertEqual(failure['phase'], 'preflight')
        self.assertFalse(failure['pending'])
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertNotIn('job_id', failure)
        opener.assert_not_called()

    def test_closed_mo2_does_not_disprove_an_existing_job(self):
        with patch('client.urllib.request.build_opener') as opener:
            with self.assertRaises(BridgePendingError) as raised:
                self.client.job('existing-job')
        self.assertEqual(raised.exception.job_id, 'existing-job')
        self.assertEqual(raised.exception.failure['phase'], 'poll')
        self.assertTrue(raised.exception.failure['pending'])
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])
        opener.assert_not_called()

    def test_refused_connection_from_stale_session_is_definite_for_new_write(self):
        self._valid_session()
        native_error = OSError('fixture Winsock refusal')
        native_error.winerror = 10061
        for error in (ConnectionRefusedError('fixture refusal'), native_error):
            with self.subTest(error=type(error).__name__):
                with patch('socket.create_connection', side_effect=error) as connect:
                    with self.assertRaisesRegex(BridgeOperationError, 'Nothing was submitted') as raised:
                        self.client.call('hide_file')
                self._assert_not_submitted(raised.exception)
                connect.assert_called_once()
                self.assertEqual(connect.call_args.args[0], ('127.0.0.1', 12345))
                self.assertTrue(self.session.is_file())

    def test_mcp_serializes_stale_session_refusal_without_job_id(self):
        self._valid_session()
        with patch('socket.create_connection', side_effect=ConnectionRefusedError('fixture refusal')):
            reply = mcp_server.dispatch({'method': 'tools/call', 'params': {
                'name': 'mo2_change', 'arguments': {'action': 'hide_file', 'params': {
                    'expected_profile': 'Fixture', 'expected_revision': 'fixture-revision',
                }},
            }}, self.client)
        failure = json.loads(reply['content'][0]['text'])
        self.assertTrue(reply['isError'])
        self.assertEqual(failure['phase'], 'preflight')
        self.assertIs(failure['pending'], False)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertNotIn('job_id', failure)

    def test_refusal_does_not_disprove_an_earlier_submission_of_a_supplied_id(self):
        self._valid_session()
        with patch('socket.create_connection', side_effect=ConnectionRefusedError('fixture refusal')) as connect:
            with self.assertRaises(BridgePendingError) as raised:
                self.client.call('hide_file', request_id='earlier-receipt')
        connect.assert_called_once()
        self.assertEqual(raised.exception.job_id, 'earlier-receipt')
        self.assertTrue(raised.exception.failure['pending'])
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_refused_receipt_poll_preserves_the_accepted_id(self):
        self._valid_session()
        receipt = b'{"job_id":"accepted-receipt","status":"running"}'
        sock = self._response_socket(b'HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: '
                                     + str(len(receipt)).encode('ascii') + b'\r\n\r\n' + receipt)
        with patch('socket.create_connection', side_effect=[sock, ConnectionRefusedError('fixture refusal')]) as connect:
            with self.assertRaises(BridgePendingError) as raised:
                self.client.call('hide_file', request_id='accepted-receipt')
        self.assertEqual(connect.call_count, 2)
        self.assertIn(b'POST /rpc', sock.sendall.call_args_list[0].args[0])
        self.assertEqual(raised.exception.job_id, 'accepted-receipt')
        self.assertEqual(raised.exception.failure['phase'], 'poll')
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_refusal_reported_after_connect_is_ambiguous(self):
        self._valid_session()
        class LostResponse(io.BytesIO):
            def readline(self, *args):
                raise ConnectionRefusedError('fixture response failure')

        sock = Mock()
        sock.makefile.return_value = LostResponse()
        with patch('socket.create_connection', return_value=sock) as connect:
            with self.assertRaises(BridgePendingError) as raised:
                self.client.call('hide_file')
        connect.assert_called_once()
        self.assertIn(b'POST /rpc', sock.sendall.call_args_list[0].args[0])
        payload = json.loads(sock.sendall.call_args_list[1].args[0])
        self.assertEqual(raised.exception.job_id, payload['request_id'])
        self.assertEqual(raised.exception.failure['phase'], 'submit')
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_redirect_is_never_followed_after_the_post_reached_a_listener(self):
        self._valid_session()
        sock = self._response_socket(b'HTTP/1.1 302 Found\r\nConnection: close\r\nContent-Length: 0\r\n'
                                     b'Location: http://127.0.0.1:12346/rpc\r\n\r\n')
        with patch('socket.create_connection', side_effect=[sock, ConnectionRefusedError('fixture redirect')]) as connect:
            with self.assertRaises(BridgePendingError) as raised:
                self.client.call('hide_file')
        connect.assert_called_once()
        self.assertIn(b'POST /rpc', sock.sendall.call_args_list[0].args[0])
        self.assertEqual(raised.exception.failure['http_status'], 302)
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_transport_failures_preserve_submission_uncertainty(self):
        self._valid_session()
        for failure in (TimeoutError('answer lost'), urllib.error.URLError('connection lost')):
            with self.subTest(failure=type(failure).__name__):
                with patch('client.urllib.request.build_opener') as opener:
                    opener.return_value.open.side_effect = failure
                    with self.assertRaises(BridgePendingError) as raised:
                        self.client.submit('write_config', {}, request_id='possible-job')
                self.assertEqual(raised.exception.job_id, 'possible-job')
                self.assertTrue(raised.exception.failure['pending'])
                self.assertTrue(raised.exception.failure['changes_may_have_occurred'])
                opener.return_value.open.assert_called_once()
                request = opener.return_value.open.call_args.args[0]
                self.assertEqual(request.get_method(), 'POST')
                self.assertEqual(json.loads(request.data)['request_id'], 'possible-job')


class ClientRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.client = BridgeClient(str(ROOT / 'fake-offline-mo2'))

    def test_lost_post_returns_original_generated_id_without_resubmitting(self):
        requests = []
        def request(endpoint, body=None):
            requests.append((endpoint, body))
            raise TimeoutError('receipt lost after server acceptance')
        self.client.request = request
        with self.assertRaises(BridgePendingError) as raised:
            self.client.call('set_mod_active', {'mod': 'Example', 'active': False})
        self.assertEqual(len(requests), 1)
        job_id = requests[0][1]['request_id']
        self.assertEqual(raised.exception.job_id, job_id)
        self.assertIn(job_id, str(raised.exception))
        self.assertEqual(raised.exception.failure['phase'], 'submit')
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])
        self.assertTrue(raised.exception.failure['pending'])

    def test_caller_supplied_id_is_preserved_on_ambiguous_post(self):
        self.client.request = Mock(side_effect=RuntimeError('connection lost'))
        with self.assertRaises(BridgePendingError) as raised:
            self.client.submit('hide_file', {}, request_id='stable-operation')
        self.assertEqual(raised.exception.job_id, 'stable-operation')
        self.assertEqual(self.client.request.call_count, 1)

    def test_pre_enqueue_auth_rejection_is_not_reported_as_changed(self):
        payload = {'error': 'Unauthorized local request'}
        self.client.request = Mock(side_effect=BridgeHTTPError(payload['error'], 403, payload=payload))
        with self.assertRaises(BridgeOperationError) as raised:
            self.client.submit('hide_file', {})
        self.assertNotIsInstance(raised.exception, BridgePendingError)
        self.assertFalse(raised.exception.failure['pending'])
        self.assertFalse(raised.exception.failure['changes_may_have_occurred'])
        self.assertEqual(raised.exception.failure['http_status'], 403)
        self.assertIsNone(raised.exception.job_id)

    def test_refusals_do_not_disprove_prior_outcome_for_the_supplied_id(self):
        job_id = 'earlier-receipt'
        for status, payload, expected in (
            (403, {'error': 'Unauthorized local request'}, None),
            (403, {'error': 'Changes are disabled', 'error_code': 'write_permission_denied',
                   'request_id': job_id, 'submitted': False}, 'write_permission_denied'),
            (503, {'error': 'Bridge request queue is full', 'error_code': 'queue_full',
                   'request_id': job_id, 'submitted': False}, 'queue_full'),
        ):
            with self.subTest(payload=payload):
                self.client.request = Mock(side_effect=BridgeHTTPError(payload['error'], status, payload=payload))
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.submit('write_config', {}, request_id=job_id)
                self.assertEqual(raised.exception.job_id, job_id)
                failure = raised.exception.failure
                self.assertEqual(failure['http_status'], status)
                self.assertEqual(failure.get('error_code'), expected)
                self.assertIs(failure['attempt_sent'], True)
                self.assertIs(failure['attempt_submitted'], False)
                self.assertIs(failure['changes_may_have_occurred'], True)
                self.assertEqual(failure['outcome'], 'unknown')
                self.client.request.assert_called_once()

    def test_ambiguous_refusals_do_not_claim_this_attempt_was_unsent(self):
        for status, payload in ((403, None), (403, {'error_code': 'write_permission_denied',
                                                   'request_id': 'another-job', 'submitted': False}),
                                (503, {'error_code': 'queue_full', 'request_id': 'earlier-receipt', 'submitted': True})):
            with self.subTest(status=status, payload=payload):
                self.client.request = Mock(side_effect=BridgeHTTPError('ambiguous refusal', status, payload=payload))
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.submit('write_config', request_id='earlier-receipt')
                failure = raised.exception.failure
                self.assertEqual(failure['job_id'], 'earlier-receipt')
                self.assertIs(failure['changes_may_have_occurred'], True)
                self.assertNotIn('attempt_submitted', failure)

    def test_invalid_supplied_request_id_is_a_definite_pre_send_failure(self):
        self.client.request = Mock()
        for bad_id in ('', '---', 'snow-\u2603', 'has space', 'a' * 81, True):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(BridgeOperationError) as raised:
                    self.client.submit('write_config', {}, request_id=bad_id)
                self.assertIsNone(raised.exception.job_id)
                self.assertIs(raised.exception.failure['attempt_sent'], False)
                self.assertIs(raised.exception.failure['changes_may_have_occurred'], False)
        self.client.request.assert_not_called()

    def test_http_failures_after_enqueue_remain_uncertain(self):
        for status in (400, 500, 503):
            with self.subTest(status=status):
                self.client.request = Mock(side_effect=BridgeHTTPError('failed after enqueue', status))
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.submit('installer_choose', {}, request_id='accepted-operation')
                self.assertEqual(raised.exception.job_id, 'accepted-operation')
                self.assertTrue(raised.exception.failure['pending'])
                self.assertTrue(raised.exception.failure['changes_may_have_occurred'])
                self.assertEqual(raised.exception.failure['http_status'], status)
                self.assertEqual(self.client.request.call_count, 1)

    def test_queue_full_message_alone_or_incomplete_response_does_not_disprove_submission(self):
        response = {'error_code': 'queue_full', 'request_id': 'possible-job', 'submitted': False}
        for status, payload in ((400, response), (503, None), (503, dict(response, request_id='other-job')),
                                (503, dict(response, submitted=True)), (503, dict(response, submitted=0))):
            with self.subTest(status=status, payload=payload):
                self.client.request = Mock(side_effect=BridgeHTTPError(
                    'Bridge request queue is full. Nothing was submitted.', status, payload=payload))
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.submit('write_config', request_id='possible-job')
                self.assertEqual(raised.exception.job_id, 'possible-job')
                self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_poll_failure_keeps_primary_id_without_resubmitting(self):
        self.client.submit = Mock(return_value={'job_id': 'original-job'})
        self.client.job = Mock(side_effect=RuntimeError('poll connection lost'))
        with self.assertRaises(BridgePendingError) as raised:
            self.client.call('write_config', {}, request_id='original-job')
        self.assertEqual(raised.exception.job_id, 'original-job')
        self.assertEqual(raised.exception.failure['phase'], 'poll')
        self.assertEqual(self.client.submit.call_count, 1)

    def test_direct_job_query_accepts_legacy_and_current_missing_receipts(self):
        for payload in ({'error': 'Unknown job ID'}, {'error': 'Unavailable', 'error_code': 'job_not_found'}):
            with self.subTest(payload=payload):
                self.client.request = Mock(side_effect=BridgeHTTPError(payload['error'], 404, payload=payload))
                with self.assertRaises(BridgeOperationError) as raised:
                    self.client.job('original-job')
                self.assertNotIsInstance(raised.exception, BridgePendingError)
                self.assertEqual(raised.exception.job_id, 'original-job')
                self.assertEqual(raised.exception.failure['http_status'], 404)
                self.assertEqual(raised.exception.failure['error_code'], 'job_not_found')
                self.assertEqual(raised.exception.failure['outcome'], 'unknown')
                self.assertIs(raised.exception.failure['pending'], False)
                self.assertIs(raised.exception.failure['changes_may_have_occurred'], True)
                self.client.request.assert_called_once_with('/jobs/original-job')

    def test_ambiguous_poll_failure_remains_pending(self):
        for error in (BridgeHTTPError('Bad route', 404), BridgeHTTPError('Forbidden', 403),
                      BridgeHTTPError('Unavailable', 503), TimeoutError('No response yet')):
            with self.subTest(error=error):
                self.client.request = Mock(side_effect=error)
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.job('original-job')
                self.assertEqual(raised.exception.job_id, 'original-job')
                self.assertIs(raised.exception.failure['pending'], True)
                self.assertIs(raised.exception.failure['changes_may_have_occurred'], True)

    def test_confirmed_missing_job_after_acceptance_does_not_resubmit(self):
        for action, possible_changes in (('write_config', True), ('snapshot', False)):
            with self.subTest(action=action):
                self.client.request = Mock(side_effect=[
                    {'job_id': 'accepted-job', 'status': 'queued'},
                    BridgeHTTPError('Unknown job ID', 404, payload={'error': 'Unknown job ID'}),
                ])
                with self.assertRaises(BridgeOperationError) as raised:
                    self.client.call(action, request_id='accepted-job')
                self.assertEqual(raised.exception.job_id, 'accepted-job')
                self.assertEqual(raised.exception.failure['action'], action)
                self.assertIs(raised.exception.failure['pending'], False)
                self.assertEqual(raised.exception.failure['outcome'], 'unknown')
                self.assertIs(raised.exception.failure['changes_may_have_occurred'], possible_changes)
                self.assertEqual([call.args[0] for call in self.client.request.call_args_list], [
                    '/rpc', '/jobs/accepted-job',
                ])

    def test_installer_helper_failure_keeps_main_and_helper_ids(self):
        self.client.submit = Mock(return_value={'job_id': 'install-job'})
        self.client.job = Mock(return_value={'job_id': 'install-job', 'status': 'running'})
        helper = BridgeOperationError({'message': 'dialog changed', 'error_type': 'ValueError',
                                      'job_id': 'helper-job', 'changes_may_have_occurred': False})
        self.client.advance_quick_install = Mock(side_effect=helper)
        with self.assertRaises(BridgePendingError) as raised:
            self.client.call('install_archive', {'name': 'Example'}, request_id='install-job')
        failure = raised.exception.failure
        self.assertEqual(failure['job_id'], 'install-job')
        self.assertEqual(failure['related_job_id'], 'helper-job')
        self.assertEqual(failure['phase'], 'installer_helper')
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(self.client.submit.call_count, 1)

    def test_missing_installer_helper_receipt_leaves_original_install_pending(self):
        self.client.request = Mock(side_effect=[
            {'job_id': 'install-job'},
            {'job_id': 'install-job', 'status': 'running'},
            {'job_id': 'helper-job'},
            BridgeHTTPError('Unknown job ID', 404, payload={'error': 'Unknown job ID'}),
        ])
        with patch('client.uuid.uuid4', return_value=types.SimpleNamespace(hex='helper-job')), \
                self.assertRaises(BridgePendingError) as raised:
            self.client.call('install_archive', {'name': 'Example'}, request_id='install-job')
        failure = raised.exception.failure
        self.assertEqual(failure['job_id'], 'install-job')
        self.assertEqual(failure['related_job_id'], 'helper-job')
        self.assertEqual(failure.get('related_error_code'), 'job_not_found')
        self.assertEqual(failure.get('related_http_status'), 404)
        self.assertNotIn('error_code', failure)
        self.assertIs(failure['pending'], True)
        self.assertEqual([call.args[0] for call in self.client.request.call_args_list], [
            '/rpc', '/jobs/install-job', '/rpc', '/jobs/helper-job',
        ])

    def quick_install_state(self, job_id='install-job'):
        return {'job_id': 'state-job', 'status': 'done', 'result': {
            'installer_open': True, 'title': 'Quick Install', 'install_job_id': job_id,
            'dialog_id': 'dialog-id', 'dialog_revision': 'observed-revision', 'controls': [
                {'name': 'nameCombo', 'value': 'Example'},
                {'name': 'okBtn', 'id': 'ok-id', 'enabled': True},
            ]}}

    def test_timer_accepted_between_state_read_and_optional_click_keeps_install_polling(self):
        self.client.submit = Mock(side_effect=[
            {'job_id': 'install-job'}, {'job_id': 'state-job'}, {'job_id': 'choose-job'}])
        self.client.job = Mock(side_effect=[
            {'job_id': 'install-job', 'status': 'running'}, self.quick_install_state(),
            {'job_id': 'choose-job', 'status': 'failed', 'failure': {
                'message': 'Installer changed. Read installer_state again before selecting an option.',
                'error_code': 'installer_changed', 'phase': 'installer_control', 'changes_may_have_occurred': False,
            }},
            {'job_id': 'install-job', 'status': 'done', 'result': {'installed': True}},
        ])
        self.assertEqual(self.client.call('update_archive', {'name': 'Example'}, request_id='install-job'),
                         {'installed': True})
        self.assertEqual([call.args[0] for call in self.client.submit.call_args_list],
                         ['update_archive', 'installer_state', 'installer_choose'])
        self.assertEqual([call.args[0] for call in self.client.job.call_args_list],
                         ['install-job', 'state-job', 'choose-job', 'install-job'])

    def test_quick_install_helper_leaves_another_jobs_dialog_alone(self):
        self.client.submit = Mock(return_value={'job_id': 'state-job'})
        self.client.job = Mock(return_value=self.quick_install_state('different-install-job'))
        self.client.advance_quick_install('Example', install_job_id='install-job')
        self.client.submit.assert_called_once_with('installer_state')

    def test_quick_install_helper_retains_other_control_failures(self):
        stale = {'message': 'Installer changed', 'phase': 'installer_control', 'error_code': 'installer_changed',
                 'changes_may_have_occurred': False}
        for failure in (dict(stale, error_code='permission_revoked'),
                        dict(stale, changes_may_have_occurred=True), dict(stale, phase='operation')):
            with self.subTest(failure=failure):
                self.client.submit = Mock(side_effect=[{'job_id': 'state-job'}, {'job_id': 'choose-job'}])
                self.client.job = Mock(side_effect=[
                    self.quick_install_state(),
                    {'job_id': 'choose-job', 'status': 'failed', 'failure': failure},
                ])
                with self.assertRaises(BridgeOperationError) as caught:
                    self.client.advance_quick_install('Example', install_job_id='install-job')
                self.assertEqual(caught.exception.job_id, 'choose-job')

    def test_failed_job_preserves_recovery_metadata(self):
        self.client.submit = Mock(return_value={'job_id': 'failed-job'})
        self.client.job = Mock(return_value={'job_id': 'failed-job', 'status': 'failed',
            'error': 'RuntimeError: saving failed', 'failure': {
                'message': 'saving failed', 'error_type': 'RuntimeError',
                'backup_id': 'backup-123', 'changes_may_have_occurred': True,
                'phase': 'operation'}})
        with self.assertRaises(BridgeOperationError) as raised:
            self.client.call('write_config', {}, request_id='failed-job')
        failure = raised.exception.failure
        self.assertEqual(failure['job_id'], 'failed-job')
        self.assertEqual(failure['backup_id'], 'backup-123')
        self.assertIn('backup-123', str(raised.exception))
        self.assertFalse(failure['pending'])
        self.assertTrue(failure['changes_may_have_occurred'])

    def test_legacy_failed_job_remains_runtime_error_with_job_id(self):
        self.client.submit = Mock(return_value={'job_id': 'legacy-job'})
        self.client.job = Mock(return_value={'job_id': 'legacy-job', 'status': 'failed', 'error': 'legacy failure'})
        with self.assertRaisesRegex(RuntimeError, 'legacy failure') as raised:
            self.client.call('write_config', {}, request_id='legacy-job')
        self.assertEqual(raised.exception.job_id, 'legacy-job')
        self.assertTrue(raised.exception.failure['changes_may_have_occurred'])

    def test_normal_deadline_pending_keeps_single_submission(self):
        self.client.submit = Mock(return_value={'job_id': 'pending-job'})
        result = self.client.call('write_config', {}, timeout=0, request_id='pending-job')
        self.assertTrue(result['pending'])
        self.assertEqual(result['job_id'], 'pending-job')
        self.assertEqual(self.client.submit.call_count, 1)

    def test_bad_receipt_or_job_payload_keeps_recovery_id(self):
        self.client.request = Mock(return_value={'unexpected': True})
        with self.assertRaises(BridgePendingError) as raised:
            self.client.call('write_config', {}, request_id='bad-receipt')
        self.assertEqual(raised.exception.job_id, 'bad-receipt')
        self.client.submit = Mock(return_value={'job_id': 'bad-job'})
        for payload in [None, {'job_id': 'bad-job', 'status': 'done'},
                        {'job_id': 'other-job', 'status': 'done', 'result': {}},
                        {'job_id': 'bad-job', 'status': 'unexpected'}]:
            with self.subTest(payload=payload):
                self.client.job = Mock(return_value=payload)
                with self.assertRaises(BridgePendingError) as raised:
                    self.client.call('write_config', {}, request_id='bad-job')
                self.assertEqual(raised.exception.job_id, 'bad-job')

    def test_success_is_unchanged(self):
        self.client.submit = Mock(return_value={'job_id': 'successful-job'})
        self.client.job = Mock(return_value={'job_id': 'successful-job', 'status': 'done', 'result': {'saved': True}})
        self.assertEqual(self.client.call('write_config', {}, request_id='successful-job'), {'saved': True})

    def test_read_failure_does_not_claim_it_changed_mods(self):
        self.client.request = Mock(side_effect=TimeoutError('read connection lost'))
        with self.assertRaises(BridgePendingError) as raised:
            self.client.call('snapshot', {}, request_id='read-job')
        self.assertFalse(raised.exception.failure['changes_may_have_occurred'])


class MCPRecoveryTests(unittest.TestCase):
    def test_real_stdio_serializes_failure_and_continues(self):
        worker = """import sys
sys.path.insert(0, sys.argv[1])
import mcp_server
from client import BridgeOperationError
class FakeClient:
    def __init__(self, *args): pass
    def call(self, *args, **kwargs):
        raise BridgeOperationError({'message':'partial failure','error_type':'OSError',
            'job_id':'stdio-job','backup_id':'stdio-backup','changes_may_have_occurred':True,
            'phase':'operation','pending':False})
mcp_server.BridgeClient=FakeClient
sys.argv=['mcp_server.py','--mo2','fake-offline']
mcp_server.main()
"""
        messages = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call', 'params': {'name': 'mo2_change',
             'arguments': {'action': 'write_config', 'params': {'expected_profile': 'Test', 'expected_revision': 'revision'}}}},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'ping'}]
        result = subprocess.run([sys.executable, '-B', '-c', worker, str(ROOT)], executable=sys.executable,
            input='\n'.join(json.dumps(x) for x in messages)+'\n',capture_output=True,text=True,timeout=10,
            env=dict(os.environ,PYTHONDONTWRITEBYTECODE='1'))
        self.assertEqual(result.returncode, 0, result.stderr)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertTrue(replies[0]['result']['isError'])
        failure = json.loads(replies[0]['result']['content'][0]['text'])
        self.assertEqual(failure['job_id'], 'stdio-job')
        self.assertEqual(failure['backup_id'], 'stdio-backup')
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertEqual(replies[1]['result'], {})

    def test_existing_validation_error_remains_readable(self):
        reply = mcp_server.dispatch({'method':'tools/call','params':{'name':'mo2_change',
            'arguments':{'action':'write_config','params':{}}}}, object())
        self.assertTrue(reply['isError'])
        self.assertIn('snapshot', reply['content'][0]['text'])


class PluginRecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tree = ast.parse((ROOT/'mo2_codex_bridge/plugin.py').read_text(encoding='utf-8'))
        plugin = next(x for x in tree.body if isinstance(x, ast.ClassDef) and x.name == 'BridgePlugin')
        names = {'enqueue','get_job','tick','fail_job','audit_job','audit_skse_event','connection_allows_write'}
        methods = [x for x in plugin.body if isinstance(x, ast.FunctionDef) and x.name in names]
        extracted = ast.ClassDef(name='ExtractedPlugin', bases=[], keywords=[], body=methods, decorator_list=[])
        module = ast.fix_missing_locations(ast.Module(body=[extracted], type_ignores=[]))
        cls.dialogs = types.SimpleNamespace(state=lambda owner:{'installer_open':False},
            choose=lambda owner,params:{'selection_applied':True},accept_quick_install=lambda owner:None)
        from threading import Event
        from mo2_codex_bridge.audit_log import append_audit
        from mo2_codex_bridge.common import RemovedActionError, removed_action_message
        from mo2_codex_bridge.job_store import JobStore, SubmissionQueueFull, WritePermissionDenied, public_job
        ns = dict(json=json,os=os,queue=queue,time=time,uuid=uuid,Event=Event,dialogs=cls.dialogs,JobStore=JobStore,public_job=public_job,
            SubmissionQueueFull=SubmissionQueueFull,
            WritePermissionDenied=WritePermissionDenied,
            RemovedActionError=RemovedActionError, removed_action_message=removed_action_message,
            WRITE_ACTIONS={'write_config','installer_choose'},
            QApplication=types.SimpleNamespace(activeModalWidget=lambda:None), append_audit=append_audit)
        exec(compile(module,str(ROOT/'mo2_codex_bridge/plugin.py'),'exec'),ns)
        cls.plugin_type=ns['ExtractedPlugin']
        cls.plugin_type.disable_epoch = 0
        cls.plugin_type.stopping = False

    def setUp(self):
        self.temporary=tempfile.TemporaryDirectory()
        self.owner=self.plugin_type()
        self.owner.data=Path(self.temporary.name)
        self.owner.jobs={}
        self.owner.pending=queue.Queue(maxsize=64)
        self.owner.busy=False
        self.owner.active_job=None
        self.owner.name=lambda:'Test bridge'
        self.owner.isActive=lambda:True
        self.owner.organizer=types.SimpleNamespace(pluginSetting=lambda *args:True)
        self.owner.ops=types.SimpleNamespace(dispatch=lambda *args:{'saved':True})

    def tearDown(self):
        self.temporary.cleanup()

    def test_partial_dispatch_failure_reaches_job_and_audit(self):
        error=OSError('partial config failure')
        error.bridge_failure={'message':str(error),'error_type':'OSError','backup_id':'original-backup',
                              'changes_may_have_occurred':True,'phase':'operation'}
        def dispatch(*args): raise error
        self.owner.ops.dispatch=dispatch
        self.owner.enqueue({'action':'write_config','params':{},'request_id':'failed-operation'})
        self.owner.tick()
        job=self.owner.get_job('failed-operation')
        self.assertEqual(job['status'],'failed')
        self.assertIn('partial config failure',job['error'])
        self.assertEqual(job['failure']['job_id'],'failed-operation')
        self.assertEqual(job['failure']['backup_id'],'original-backup')
        self.assertTrue(job['failure']['changes_may_have_occurred'])
        audit=json.loads((self.owner.data/'audit.jsonl').read_text())
        self.assertEqual(audit['backup_id'],'original-backup')
        self.assertEqual(audit['failure'],job['failure'])
        self.assertFalse(self.owner.busy)
        self.assertIsNone(self.owner.active_job)

    def _transport_connections(self):
        # Use the real HTTP encoding and parsing with in-memory sockets.
        fixture_name = 'mo2_codex_bridge.transport_fixture'
        spec = importlib.util.spec_from_file_location(fixture_name, ROOT / 'mo2_codex_bridge/transport.py')
        qt_modules = {'PyQt6': types.ModuleType('PyQt6'),
                      'PyQt6.QtCore': types.SimpleNamespace(QTimer=object),
                      'PyQt6.QtNetwork': types.SimpleNamespace(QHostAddress=object, QTcpServer=object)}
        with patch.dict(sys.modules, qt_modules):
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        transport = module.LocalTransport.__new__(module.LocalTransport)
        transport.owner = self.owner
        transport.owner.token = 'fixture-token'
        transport.server_port = 12345
        transport.connections = {}
        root = self.owner.data / 'fixture-mo2'
        session = root / 'plugins/data/mo2_codex_bridge/session.json'
        session.parent.mkdir(parents=True)
        session.write_text(json.dumps({'mo2_path': str(root.resolve()), 'host': '127.0.0.1', 'port': transport.server_port,
                                       'token': transport.owner.token}), encoding='utf-8')

        def connect(*args, **kwargs):
            request = bytearray()
            client_socket = Mock()
            client_socket.sendall.side_effect = request.extend
            server_socket = Mock()
            transport.connections[server_socket] = module._Request(deadline=0)
            server_socket.bytesAvailable.side_effect = lambda: len(request)
            def read(size):
                data = bytes(request[:size])
                del request[:size]
                return data
            server_socket.read.side_effect = read
            def serve(*args):
                try:
                    transport.receive(server_socket)
                    server_socket.write.assert_called_once()
                    return io.BytesIO(server_socket.write.call_args.args[0])
                finally:
                    del transport.connections[server_socket]
            client_socket.makefile.side_effect = serve
            return client_socket

        return BridgeClient(root), patch('socket.create_connection', side_effect=connect)

    def test_queue_full_is_definite_mcp_refusal_without_claim_or_job(self):
        for i in range(64):
            self.owner.enqueue({'action': 'snapshot', 'request_id': f'occupied-{i}'})
        client, connections = self._transport_connections()
        with connections as connect, patch('client.uuid.uuid4', return_value=types.SimpleNamespace(hex='never-claimed')):
            reply = mcp_server.dispatch({'method': 'tools/call', 'params': {
                'name': 'mo2_change', 'arguments': {'action': 'write_config', 'params': {
                    'expected_profile': 'Fixture', 'expected_revision': 'fixture-revision',
                }},
            }}, client)
        connect.assert_called_once()
        self.assertTrue(reply['isError'])
        failure = json.loads(reply['content'][0]['text'])
        self.assertEqual(failure['error_code'], 'queue_full')
        self.assertEqual(failure['http_status'], 503)
        self.assertIn('Nothing was submitted', failure['message'])
        self.assertIs(failure['pending'], False)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertNotIn('job_id', failure)
        self.assertIsNone(self.owner.get_job('never-claimed'))
        self.assertFalse((self.owner.data / 'mutation-receipts').exists())
        self.assertEqual(self.owner.pending.qsize(), 64)

    def test_mcp_compact_snapshot_survives_full_inventory_retention_limit(self):
        import test_bridge

        sandbox = self.owner.data / 'fixture-instance'
        sandbox.mkdir()
        organizer = test_bridge.Organizer(sandbox)
        model = organizer.ml
        count = 20_000
        names = [f'Fixture {index:05d} {"x" * 140}' for index in range(count)]
        positions = dict(zip(names, range(count)))
        representative = model.mods['A']
        model.allModsByProfilePriority = lambda: names
        model.getMod = lambda name: representative
        model.priority = positions.__getitem__
        mobase = types.SimpleNamespace(ModState=test_bridge.ModState, PluginState=test_bridge.PluginState)
        self.owner.ops = test_bridge.Operations(organizer, mobase, self.owner.data, lambda: None)
        expected_revision = self.owner.ops.snapshot()['revision']
        client, connections = self._transport_connections()
        enqueue = self.owner.enqueue

        def finish_after_queue(request):
            receipt = enqueue(request)
            self.owner.tick()
            return receipt

        def request(params):
            response = mcp_server.dispatch({'method': 'tools/call', 'params': {'name': 'mo2_inspect',
                'arguments': {'action': 'snapshot', 'params': params}}}, client)
            return response['isError'], json.loads(response['content'][0]['text'])

        with connections, patch.object(self.owner, 'enqueue', side_effect=finish_after_queue):
            failed, full_failure = request({})
            compact_failed, compact = request({'compact': True})
        self.assertTrue(failed)
        self.assertEqual(full_failure['error_type'], 'ResultRetentionLimit')
        self.assertFalse(full_failure['changes_may_have_occurred'])
        self.assertFalse(compact_failed, compact)
        self.assertEqual(compact['revision'], expected_revision)
        self.assertEqual(compact['profile'], 'Test')
        self.assertEqual(compact['mod_count'], count)
        self.assertEqual(compact['plugin_count'], 2)
        self.assertFalse({'mods', 'plugins'} & compact.keys())
        self.assertLess(len(json.dumps(compact)), 4096)
        self.assertFalse((self.owner.data / 'mutation-receipts').exists())

    def test_full_queue_preserves_existing_mutation_identity_after_restart(self):
        client, connections = self._transport_connections()
        with connections:
            self.assertEqual(client.submit('write_config', {'text': 'owned'}, 'existing-write')['status'], 'queued')
            self.owner.tick()
            self.owner.jobs = {}
            for i in range(64):
                self.owner.enqueue({'action': 'snapshot', 'request_id': f'occupied-{i}'})
            self.assertEqual(client.submit('write_config', {'text': 'owned'}, 'existing-write')['status'], 'done')
            with self.assertRaises(BridgePendingError) as raised:
                client.submit('write_config', {'text': 'different'}, 'existing-write')
        self.assertEqual(raised.exception.job_id, 'existing-write')
        self.assertEqual(self.owner.pending.qsize(), 64)

    def test_post_reservation_queue_failure_keeps_job_id(self):
        client, connections = self._transport_connections()
        with connections, patch.object(self.owner.pending, 'put_nowait', side_effect=queue.Full):
            with self.assertRaises(BridgePendingError) as raised:
                client.submit('write_config', request_id='reserved-before-failure')
        self.assertEqual(raised.exception.job_id, 'reserved-before-failure')
        self.assertEqual(raised.exception.failure['http_status'], 400)
        self.assertEqual(self.owner.get_job('reserved-before-failure')['status'], 'failed')

    def test_pre_dispatch_rejection_reports_no_changes(self):
        self.owner.ops.dispatch = Mock()
        for i, setting in enumerate((False, None, 0, 1, 'false', 'true', [], {})):
            with self.subTest(setting=setting):
                job_id = f'preflight-rejection-{i}'
                self.owner.organizer.pluginSetting = Mock(return_value=True)
                self.owner.enqueue({'action': 'write_config', 'request_id': job_id})
                self.owner.organizer.pluginSetting.return_value = setting
                self.owner.tick()
                job = self.owner.get_job(job_id)
                self.assertEqual(job['status'], 'failed')
                failure = job['failure']
                self.assertIs(failure['changes_may_have_occurred'], False)
                self.assertEqual(failure['phase'], 'preflight')
        self.owner.ops.dispatch.assert_not_called()

    def test_unknown_permission_refuses_new_writes_at_connector_without_claim_and_allows_reads(self):
        client, connections = self._transport_connections()
        self.owner.organizer.pluginSetting = Mock()
        with connections, patch.object(self.dialogs, 'choose', wraps=self.dialogs.choose) as choose:
            for i, setting in enumerate((False, None, 0, 1, 'false', 'true', [], {})):
                self.owner.organizer.pluginSetting.return_value = setting
                for action in ('write_config', 'installer_choose'):
                    with self.subTest(setting=setting, action=action):
                        request_id = f'{action.replace("_", "-")}-{i}'
                        with patch('client.uuid.uuid4', return_value=types.SimpleNamespace(hex=request_id)):
                            with self.assertRaises(BridgeOperationError) as raised:
                                client.submit(action)
                        self.assertEqual(raised.exception.failure['error_code'], 'write_permission_denied')
                        self.assertEqual(raised.exception.failure['http_status'], 403)
                        self.assertIs(raised.exception.failure['pending'], False)
                        self.assertIs(raised.exception.failure['changes_may_have_occurred'], False)
                        self.assertIs(raised.exception.failure['attempt_submitted'], False)
                        self.assertIsNone(self.owner.get_job(request_id))
            self.assertEqual(self.owner.pending.qsize(), 0)
            self.assertFalse((self.owner.data / 'mutation-receipts').exists())
            self.assertEqual(client.submit('snapshot', request_id='inspect-only')['status'], 'queued')
            self.assertEqual(client.job('inspect-only')['status'], 'queued')
            self.owner.tick()
            self.assertEqual(client.job('inspect-only')['status'], 'done')
            self.assertEqual(client.call('installer_state'), {'installer_open': False})
        choose.assert_not_called()

    def test_revocation_leaves_same_id_and_durable_mutation_receipt_readable(self):
        client, connections = self._transport_connections()
        self.owner.ops.dispatch = Mock(return_value={'saved': True})
        with connections:
            client.submit('write_config', {'text': 'owned'}, 'original-write')
            self.owner.tick()
            self.owner.jobs = {}
            self.owner.organizer.pluginSetting = Mock(return_value=None)
            self.assertEqual(client.submit('write_config', {'text': 'owned'}, 'original-write')['status'], 'done')
            self.assertEqual(client.job('original-write')['result'], {'saved': True})
        self.owner.ops.dispatch.assert_called_once_with('write_config', {'text': 'owned'})

    def test_expired_read_receipt_is_terminal_unknown_through_mcp_and_transport(self):
        client, connections = self._transport_connections()
        with connections as connect:
            client.submit('snapshot', request_id='fixture-expired')
            self.assertEqual(client.job('fixture-expired')['status'], 'queued')
            self.owner.tick()
            self.assertEqual(client.job('fixture-expired')['status'], 'done')
            clock = self.owner.jobs.clock
            self.owner.jobs.clock = lambda: clock() + self.owner.jobs.read_ttl + 1
            reply = mcp_server.dispatch({'method': 'tools/call', 'params': {
                'name': 'mo2_job', 'arguments': {'job_id': 'fixture-expired'},
            }}, client)
        self.assertEqual(connect.call_count, 4)
        self.assertTrue(reply['isError'])
        failure = json.loads(reply['content'][0]['text'])
        self.assertEqual(failure['job_id'], 'fixture-expired')
        self.assertEqual(failure.get('error_code'), 'job_not_found')
        self.assertEqual(failure['outcome'], 'unknown')
        self.assertEqual(failure['http_status'], 404)
        self.assertIs(failure['pending'], False)
        self.assertIs(failure['changes_may_have_occurred'], True)
        self.assertIn('before retrying', failure['message'])

    def test_queue_expiration_has_structured_no_change_outcome(self):
        self.owner.enqueue({'action':'write_config','request_id':'expired-operation'})
        self.owner.jobs['expired-operation']['created']-=61
        self.owner.tick()
        job=self.owner.get_job('expired-operation')
        self.assertEqual(job['status'],'failed')
        self.assertFalse(job['failure']['changes_may_have_occurred'])
        self.assertEqual(job['failure']['phase'],'queued')
        audit=json.loads((self.owner.data/'audit.jsonl').read_text())
        self.assertEqual(audit['failure']['job_id'],'expired-operation')

    def test_installer_control_failure_preserves_job_and_audit(self):
        def choose(*args): raise ValueError('installer changed')
        with patch.object(self.dialogs,'choose',choose):
            self.owner.enqueue({'action':'installer_choose','request_id':'installer-choice'})
        job=self.owner.get_job('installer-choice')
        self.assertEqual(job['status'],'failed')
        self.assertEqual(job['failure']['job_id'],'installer-choice')
        self.assertEqual(job['failure']['phase'],'installer_control')
        audit=json.loads((self.owner.data/'audit.jsonl').read_text())
        self.assertEqual(audit['failure'],job['failure'])


    def test_post_selection_audit_failure_preserves_success_and_warning(self):
        fail_audit = Mock(side_effect=PermissionError('simulated audit write denial'))
        with patch.dict(self.owner.audit_job.__func__.__globals__, append_audit=fail_audit):
            receipt = self.owner.enqueue({'action':'installer_choose','request_id':'selected-before-audit-failed'})
        self.assertEqual(receipt['status'], 'done')
        job = self.owner.get_job(receipt['job_id'])
        self.assertEqual(job['status'], 'done')
        self.assertTrue(job['result']['selection_applied'])
        self.assertFalse(job['audit_recorded'])
        self.assertFalse(job['result']['audit_recorded'])
        self.assertIn('audit write denial', job['result']['audit_error'])
        client = BridgeClient(str(ROOT/'fake-offline-mo2'))
        client.submit = Mock(return_value=receipt)
        client.job = Mock(return_value=job)
        result = client.call('installer_choose', {}, request_id=receipt['job_id'])
        self.assertTrue(result['selection_applied'])
        self.assertFalse(result['audit_recorded'])
        self.assertEqual(client.submit.call_count, 1)

    def test_operation_and_audit_failure_keep_original_recovery_metadata(self):
        error=OSError('original partial failure')
        error.bridge_failure={'message':str(error),'error_type':'OSError','backup_id':'recovery-before-audit',
                              'changes_may_have_occurred':True,'phase':'operation'}
        def dispatch(*args): raise error
        self.owner.ops.dispatch=dispatch
        self.owner.enqueue({'action':'write_config','request_id':'partial-before-audit-failed'})
        fail_audit = Mock(side_effect=OSError('simulated full audit disk'))
        with patch.dict(self.owner.audit_job.__func__.__globals__, append_audit=fail_audit):
            self.owner.tick()
        job=self.owner.get_job('partial-before-audit-failed')
        self.assertEqual(job['status'],'failed')
        self.assertIn('original partial failure',job['error'])
        self.assertEqual(job['failure']['backup_id'],'recovery-before-audit')
        self.assertFalse(job['failure']['audit_recorded'])
        self.assertIn('full audit disk',job['failure']['audit_error'])
        self.assertTrue(job['failure']['changes_may_have_occurred'])


if __name__ == '__main__':
    unittest.main(verbosity=2)
