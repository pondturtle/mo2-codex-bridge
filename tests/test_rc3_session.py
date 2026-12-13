"""Installation binding through the connector and an in-memory bridge transport."""

import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import client
import mcp_server
import test_client_recovery


class SessionBindingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        test_client_recovery.PluginRecoveryTests.setUpClass()

    def setUp(self):
        fixture = test_client_recovery.PluginRecoveryTests()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.bridge, self.connections = fixture._transport_connections()
        self.owner = fixture.owner
        self.root = self.bridge.mo2
        self.session = self.root / 'plugins/data/mo2_codex_bridge/session.json'
        self.record = json.loads(self.session.read_bytes())
        self.params = {'expected_profile': 'Test', 'expected_revision': 'identical'}

    def publish(self, **changes):
        self.session.write_text(json.dumps({**self.record, **changes}), encoding='utf-8')

    def test_copied_session_never_sends_even_with_matching_profile_and_revision(self):
        other = self.root.parent / 'Another MO2'
        copied = other / self.session.relative_to(self.root)
        copied.parent.mkdir(parents=True)
        copied.write_bytes(self.session.read_bytes())
        bridge = client.BridgeClient(other)
        with self.connections as connect:
            for name, args in [
                ('mo2_inspect', {'action': 'status'}),
                ('mo2_change', {'action': 'hide_file', 'params': self.params}),
                ('mo2_job', {'job_id': 'past'}),
            ]:
                reply = mcp_server.dispatch({'method': 'tools/call', 'params': {
                    'name': name, 'arguments': args}}, bridge)
                self.assertTrue(reply['isError'])
                raw = reply['content'][0]['text']
                self.assertNotIn(self.record['token'], raw)
                self.assertNotIn(self.root.name, raw)
                failure = json.loads(raw)
                self.assertEqual(failure['error_code'], 'session_installation_unverified')
                if name == 'mo2_job':
                    self.assertEqual(failure['job_id'], 'past')
                    self.assertTrue(failure['changes_may_have_occurred'])
                else:
                    self.assertFalse(failure['attempt_sent'])
                    self.assertFalse(failure['changes_may_have_occurred'])
            connect.assert_not_called()
        self.assertEqual(self.owner.jobs, {})

    def test_session_replaced_between_submission_and_poll_then_restored(self):
        with self.connections as connect:
            self.bridge.submit('hide_file', self.params, request_id='prior')
            self.owner.tick()
            self.publish(mo2_path=str(self.root.parent / 'other'))
            with self.assertRaises(client.BridgePendingError) as poll:
                self.bridge.job('prior')
            self.assertEqual(poll.exception.job_id, 'prior')
            with self.assertRaises(client.BridgePendingError) as retry:
                self.bridge.submit('hide_file', self.params, request_id='prior')
            self.assertFalse(retry.exception.failure['attempt_sent'])
            self.assertTrue(retry.exception.failure['changes_may_have_occurred'])
            self.assertEqual(retry.exception.failure['outcome'], 'unknown')
            self.assertEqual(retry.exception.failure['next_read_only_check']['params'], {'job_id': 'prior'})
            connect.assert_called_once()

            # A matching path does not authenticate a stale session after restart.
            self.owner.token = 'new-fixture'
            self.publish()
            with self.assertRaises(client.BridgeOperationError) as stale:
                self.bridge.submit('hide_file', self.params)
            self.assertEqual(stale.exception.failure['http_status'], 403)
            self.assertFalse(stale.exception.failure['attempt_submitted'])
            self.publish(token=self.owner.token)
            self.assertEqual(self.bridge.job('prior')['status'], 'done')
            self.assertEqual(list(self.owner.jobs), ['prior'])

    def test_unknown_legacy_and_conflicting_installations_refuse_before_connect(self):
        legacy = self.record.copy()
        del legacy['mo2_path']
        duplicate = '{"mo2_path":"different",' + json.dumps(self.record)[1:]
        paths = (None, '', 13, [], {}, 'relative', '.', str(self.root) + '\x00',
                 str(self.root) + '-other', r'\\invalid\share\mo2')
        with patch('client.urllib.request.build_opener') as opener, patch.object(Path, 'samefile') as same:
            for raw in [json.dumps(legacy), duplicate, *(
                    json.dumps(dict(self.record, mo2_path=path)) for path in paths)]:
                self.session.write_text(raw, encoding='utf-8')
                with self.assertRaises(client.BridgeOperationError) as caught:
                    self.bridge.submit('status')
                self.assertFalse(caught.exception.failure['attempt_sent'])
            opener.assert_not_called()
            same.assert_not_called()

    def test_legacy_record_with_path_and_equivalent_windows_spelling(self):
        with self.connections as connect:
            self.publish(mo2_path=self.root.as_posix() + '/.')
            self.bridge.submit('status')
            connect.assert_called_once()
            if os.name == 'nt':
                self.publish(mo2_path=str(self.root.with_name(self.root.name.upper())))
                self.bridge.submit('status')
                for effect in (lambda other: False, PermissionError()):
                    with patch.object(Path, 'samefile', side_effect=effect):
                        with self.assertRaises(client.BridgeOperationError):
                            self.bridge.submit('status')
                self.assertEqual(connect.call_count, 2)

    def test_linked_installation_override_is_unsupported(self):
        alias = self.root.parent / 'alias'
        if os.name == 'nt':
            from test_036_rc2_audit_log import junction
            junction(alias, self.root)
        else:
            alias.symlink_to(self.root, target_is_directory=True)
        with self.connections as connect:
            with self.assertRaisesRegex(client.BridgeOperationError, 'Linked MO2'):
                client.BridgeClient(alias).submit('status')
            connect.assert_not_called()

    def test_duplicate_configuration_does_not_redirect_requests(self):
        config = self.root.parent / '.mo2-codex-bridge' / 'config.json'
        config.parent.mkdir()
        config.write_text('{"mo2_path":"different",' + json.dumps({'mo2_path': str(self.root)})[1:],
                          encoding='utf-8')
        with (self.connections as connect, patch.object(Path, 'home', return_value=self.root.parent),
              patch.dict(os.environ, MO2_PATH='')):
            with self.assertRaisesRegex(client.BridgeOperationError, 'config.json'):
                client.BridgeClient().submit('status')
            connect.assert_not_called()
            client.BridgeClient(self.root).submit('status')
            connect.assert_called_once()

    def test_relative_environment_cannot_select_working_directory(self):
        from contextlib import chdir
        with self.connections as connect, chdir(self.root), patch.dict(os.environ, MO2_PATH='.'):
            with self.assertRaises(client.BridgePendingError) as caught:
                client.BridgeClient().submit('hide_file', self.params, request_id='prior')
            self.assertEqual(caught.exception.job_id, 'prior')
            self.assertFalse(caught.exception.failure['attempt_sent'])
            self.assertTrue(caught.exception.failure['changes_may_have_occurred'])
            connect.assert_not_called()
            client.BridgeClient(self.root).submit('status')
            connect.assert_called_once()

    def test_blank_override_cannot_fall_back_to_another_installation(self):
        with self.connections as connect, patch.dict(os.environ, MO2_PATH=str(self.root)):
            for value in ('', ' ', '\x00'):
                with self.assertRaises(client.BridgeOperationError) as caught:
                    client.BridgeClient(value).submit('hide_file', self.params)
                self.assertFalse(caught.exception.failure['attempt_sent'])
            connect.assert_not_called()
            client.BridgeClient().submit('status')
            connect.assert_called_once()
