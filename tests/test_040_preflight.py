"""Submission and native installer refusals through disposable connector fixtures."""
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import client
import mcp_server
import test_client_recovery
import test_dialogs_safety as qt


class ConnectorConfigurationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = root / '.mo2-codex-bridge' / 'config.json'
        self.config.parent.mkdir()
        self.enterContext(patch.object(Path, 'home', return_value=root))
        self.enterContext(patch.dict(os.environ, MO2_PATH=''))
        self.opener = self.enterContext(patch('client.urllib.request.build_opener'))

    def test_bad_fallback_does_not_prevent_mcp_startup_or_discovery(self):
        self.config.write_bytes(b'{"mo2_path": "private-fixture"')
        requests = [{'method': 'initialize'}, {'method': 'tools/list'},
                    {'method': 'tools/call', 'params': {'name': 'mo2_inspect', 'arguments': {'action': 'status'}}}]
        lines = [json.dumps(dict(item, id=i, jsonrpc='2.0')) for i, item in enumerate(requests)]
        with (io.TextIOWrapper(io.BytesIO('\n'.join(lines).encode())) as source,
              io.TextIOWrapper(io.BytesIO()) as sink,
              patch.object(sys, 'argv', ['mcp_server.py']),
              patch.object(sys, 'stdin', source), patch.object(sys, 'stdout', sink)):
            mcp_server.main()
            raw = sink.buffer.getvalue()
        init, discovery, status = [json.loads(line)['result'] for line in raw.splitlines()]
        self.assertIn('serverInfo', init)
        self.assertIn('mo2_inspect', [entry['name'] for entry in discovery['tools']])
        self.assertTrue(status['isError'])
        failure = json.loads(status['content'][0]['text'])
        self.assertIn('config.json', failure['message'])
        self.assertFalse(failure['attempt_sent'])
        self.assertNotIn(b'private-fixture', raw)
        self.opener.assert_not_called()

    def test_malformed_and_unreadable_fallback_refuse_without_sending(self):
        for raw in (b'{', b'\xff', b'[]', b'{}', b'null', b'{"mo2_path": 42}',
                    b'{"mo2_path": " "}', b'{"mo2_path": "\\u0000"}',
                    b'{"mo2_path":"."}', b'{"mo2_path":"nested/mo2"}', b'{"mo2_path":"C:relative"}'):
            with self.subTest(raw=raw):
                self.config.write_bytes(raw)
                bridge = client.BridgeClient()
                with self.assertRaises(client.BridgeOperationError) as caught:
                    bridge.submit('write_config')
                self.assertIn('config.json', caught.exception.failure['message'])
                self.assertFalse(caught.exception.failure['attempt_sent'])
                self.assertFalse(caught.exception.failure['changes_may_have_occurred'])
        with patch.object(Path, 'read_text', side_effect=PermissionError('private-fixture')):
            with self.assertRaises(client.BridgePendingError) as retry:
                client.BridgeClient().submit('write_config', request_id='prior')
        self.assertEqual(retry.exception.job_id, 'prior')
        self.assertTrue(retry.exception.failure['changes_may_have_occurred'])
        self.assertFalse(retry.exception.failure['attempt_sent'])
        self.assertNotIn('private-fixture', str(retry.exception))
        self.opener.assert_not_called()

    def test_missing_valid_and_overridden_configuration(self):
        with self.assertRaisesRegex(client.BridgeOperationError, '--mo2'):
            client.BridgeClient().submit('status')
        folder = self.config.parent / 'mock'
        self.config.write_text(json.dumps({'mo2_path': str(folder)}), encoding='utf-8')
        self.assertEqual(client.BridgeClient().mo2, folder.resolve())
        self.config.write_bytes(b'{')
        with patch.dict(os.environ, MO2_PATH=str(folder)):
            self.assertEqual(client.BridgeClient().mo2, folder.resolve())
            self.assertEqual(client.BridgeClient(folder.parent).mo2, folder.parent.resolve())
        self.opener.assert_not_called()


class PreflightTransportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_client_recovery.PluginRecoveryTests.setUpClass()

    def setUp(self):
        self.fixture = test_client_recovery.PluginRecoveryTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)
        self.owner = self.fixture.owner
        self.bridge, self.connections = self.fixture._transport_connections()

    def test_one_mib_ascii_and_unicode_configs_reach_the_original_job_intact(self):
        with self.connections:
            for label, text in [('plain', 'a' * 1_048_576), ('unicode', 'á' * 524_288)]:
                params = dict(mod='A', path='options.ini', text=text, expected_sha256='0' * 64,
                              expected_revision='1' * 64, expected_profile='Test')
                self.assertEqual(len(text.encode()), 1_048_576)
                self.bridge.submit('write_config', params, request_id=label)
                self.assertEqual(self.owner.jobs[label]['params'], params)
                self.owner.tick()
                self.assertEqual(self.bridge.job(label)['status'], 'done')

    def test_encoded_limit_includes_the_envelope_and_utf8_bytes(self):
        # A backslash costs two JSON bytes. Vary that fraction in a 1 MiB config.
        params = dict(mod='A', path='options.ini', text='', expected_sha256='0' * 64,
                      expected_revision='1' * 64, expected_profile='Příliš')
        for delta in (-1, 0, 1):
            job_id = 'boundary-' + str(delta)
            envelope = dict(action='write_config', params=params, request_id=job_id)
            overhead = len(json.dumps(envelope, ensure_ascii=False).encode())
            ordinary = overhead - delta
            text = 'a' * ordinary + '\\' * (1024 * 1024 - ordinary)
            with self.subTest(delta=delta), self.connections as connect:
                if delta <= 0:
                    result = self.bridge.submit('write_config', dict(params, text=text), request_id=job_id)
                    self.assertEqual(result['status'], 'queued')
                    self.assertEqual(self.owner.jobs[job_id]['params']['text'], text)
                    connect.assert_called_once()
                else:
                    with self.assertRaises(client.BridgePendingError) as retry:
                        self.bridge.submit('write_config', dict(params, text=text), request_id=job_id)
                    failure = retry.exception.failure
                    self.assertEqual(failure['job_id'], job_id)
                    self.assertTrue(failure['changes_may_have_occurred'])
                    self.assertEqual(failure['outcome'], 'unknown')
                    self.assertFalse(failure['attempt_sent'])
                    self.assertEqual(failure['request_bytes'], 2_097_153)
                    self.assertEqual(failure['limit_bytes'], 2_097_152)
                    self.assertNotIn(job_id, self.owner.jobs)
                    connect.assert_not_called()

    def test_escaped_config_is_refused_before_any_new_mcp_submission(self):
        params = dict(expected_revision='1' * 64, expected_profile='Test',
                      mod='A', path='options.ini', text='\\' * 1_048_576)
        with self.connections as connect:
            result = mcp_server.dispatch({'method': 'tools/call', 'params': {
                'name': 'mo2_change', 'arguments': {'action': 'write_config', 'params': params}}}, self.bridge)
        self.assertTrue(result['isError'])
        failure = json.loads(result['content'][0]['text'])
        self.assertEqual(failure['error_code'], 'request_too_large')
        self.assertGreater(failure['request_bytes'], failure['limit_bytes'])
        self.assertEqual(failure['phase'], 'preflight')
        self.assertNotIn('job_id', failure)
        self.assertFalse(failure['changes_may_have_occurred'])
        self.assertFalse(failure['pending'])
        self.assertFalse(failure['attempt_submitted'])
        connect.assert_not_called()
        self.assertFalse(self.owner.jobs)

    def test_invalid_installer_selection_is_distinct_from_parent_or_native_failure(self):
        modal = qt.InstallerChoiceTests()
        modal.setUp()
        self.addCleanup(modal.tearDown)
        self.owner.active_job = modal.owner.active_job
        self.owner.busy = self.owner.archive_native_active = True
        self.owner.organizer = modal.owner.organizer
        self.owner.ops = modal.owner.ops
        modal.owner = self.owner
        menu, button = qt.Combo('nameCombo', ('fixture AI MADE', 'Other')), qt.Button('nextBtn')
        modal.dialog.populate([menu, button])
        with (patch.object(self.fixture.dialogs, 'choose', qt.dialogs.choose), self.connections):
            for label, params in (
                    ('invalid-index', modal.request(menu, index=2)),
                    ('invalid-control', dict(modal.request(menu), control_id=[])),
                    ('invalid-checked', modal.request(button, checked=False))):
                with self.subTest(label=label):
                    with self.assertRaises(client.BridgeOperationError) as refused:
                        self.bridge.call('installer_choose', params, request_id=label)
                    failure = refused.exception.failure
                    self.assertEqual(failure['job_id'], label)
                    self.assertFalse(failure['changes_may_have_occurred'])
                    self.assertEqual(failure['install_job_id'], 'fixtureinstall')
                    self.assertEqual(failure['next_read_only_check'],
                                     {'tool': 'mo2_job', 'params': {'job_id': 'fixtureinstall'}})
                    self.assertFalse(failure['pending'])
                    self.assertFalse(self.bridge.job(label)['failure']['changes_may_have_occurred'])
            self.assertEqual((menu.index, button.clicks), (0, 0))
            self.assertIs(self.owner.active_job, modal.owner.active_job)
            with patch.object(button, 'on_click', side_effect=ValueError('native handler failed')):
                with self.assertRaises(client.BridgeOperationError) as touched:
                    self.bridge.call('installer_choose', modal.request(button), request_id='native-failure')
            self.assertEqual(button.clicks, 1)
            self.assertTrue(touched.exception.failure['changes_may_have_occurred'])
