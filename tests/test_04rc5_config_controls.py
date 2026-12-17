"""Connector configuration and installer choices through isolated public paths."""
import json
import os
from pathlib import Path
import unittest
from unittest.mock import patch

import client
import test_040_preflight as preflight
import test_dialogs_safety as qt
import test_stable_connector_setup as fixtures


class ConfigurationTests(unittest.TestCase):
    setUp = fixtures.StableConnectorTests.setUp
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install

    def test_existing_settings_must_be_valid_before_upgrading_or_registering(self):
        setup = fixtures.setup
        self.install()
        component = self.mo2 / 'plugins/mo2_codex_bridge'
        plugin = self.server.parent / '.codex-plugin/plugin.json'
        files = (self.config, self.server, self.mcp, plugin)
        originals = {path: path.read_bytes() for path in files}
        inventory = setup.inventory(component)
        valid = originals[self.config].decode()
        for path, invalid in (
                (self.config, b'{}'), (self.config, b'{"mo2_path":null}'),
                (self.config, b'{"mo2_path":"relative"}'), (self.config, b'["private-value"]'),
                (self.config, valid.encode('utf-16')),
                (self.mcp, b'{"mcpServers":{"private-value":{}}'),
                (plugin, br'{"other":"\uD800"}'), (plugin, b'{"other":NaN}')):
            with self.subTest(path=path.name, invalid=invalid[:15]):
                path.write_bytes(invalid)
                try:
                    before = {p: p.read_bytes() for p in files}
                    with (patch.object(setup, 'atomic_bytes') as write, patch.object(setup, 'install') as swap,
                          patch.object(setup, 'codex_registration') as register,
                          self.assertRaisesRegex(ValueError, 'repair') as refusal):
                        self.install(register_codex=True)
                    self.assertIn(path.name, str(refusal.exception))
                    self.assertNotIn('private-value', str(refusal.exception))
                    write.assert_not_called()
                    swap.assert_not_called()
                    register.assert_not_called()
                    self.assertEqual(before, {p: p.read_bytes() for p in files})
                    self.assertEqual(inventory, setup.inventory(component))
                finally:
                    path.write_bytes(originals[path])

    def test_missing_and_damaged_settings_give_different_recovery_steps(self):
        with (patch.object(Path, 'home', return_value=self.home), patch.dict(os.environ, MO2_PATH=''),
              patch('client.urllib.request.build_opener') as opener):
            with self.assertRaises(client.BridgeOperationError) as missing:
                client.BridgeClient().submit('status')
            self.assertIn('missing', str(missing.exception))
            self.assertIn('setup.py --mo2', str(missing.exception))
            self.assertFalse(self.config.exists())
            self.install()
            valid = self.config.read_bytes()
            self.config.write_bytes(b'{"private-value":')
            with self.assertRaises(client.BridgePendingError) as prior:
                client.BridgeClient().submit('write_config', request_id='prior')
            failure = prior.exception.failure
            self.assertIn('repair', failure['message'])
            self.assertIn('registration', failure['message'])
            self.assertNotIn('private-value', failure['message'])
            self.assertFalse(failure['attempt_sent'])
            self.assertEqual((failure['job_id'], failure['outcome']), ('prior', 'unknown'))
            self.config.write_bytes(b'\xef\xbb\xbf' + valid)
            self.assertEqual(client.BridgeClient().mo2, self.mo2)
            self.assertEqual(self.install()['configuration'], 'written')
            self.assertEqual(json.loads(self.config.read_bytes())['mo2_path'], str(self.mo2))
            opener.assert_not_called()


class InstallerChoiceTransportTests(unittest.TestCase):
    setUpClass = preflight.PreflightTransportTests.setUpClass
    setUp = preflight.PreflightTransportTests.setUp

    def test_refused_input_receipts_do_not_mutate_or_replay_the_parent(self):
        modal = qt.InstallerChoiceTests()
        modal.setUp()
        self.addCleanup(modal.tearDown)
        parent = self.owner.active_job = modal.owner.active_job
        self.owner.busy = self.owner.archive_native_active = True
        self.owner.organizer = modal.owner.organizer
        self.owner.ops = modal.owner.ops
        self.owner.connection_allows_write = lambda: True
        modal.owner = self.owner
        option, field, next_button = qt.Choice(), qt.Line('name', 'original'), qt.Button('nextBtn')
        modal.dialog.populate([option, field, next_button])
        initial = qt.dialogs.state(self.owner)
        authorize = qt.dialogs._authorize

        def substitute(owner, params):
            current = authorize(owner, params)
            if params['control_id'] == str(id(next_button)):
                # Simulate a live control that no longer has a supported type.
                owner.installer_controls[params['control_id']] = qt.Widget()
            return current

        with (patch.object(self.fixture.dialogs, 'choose', wraps=qt.dialogs.choose) as choose,
              patch.object(qt.dialogs, '_authorize', substitute), self.connections):
            for label, params, reason in (
                    ('number', modal.request(option, checked=1), 'boolean'),
                    ('string', modal.request(option, checked='false'), 'boolean'),
                    ('missing', modal.request(option), 'boolean'),
                    ('text', modal.request(field), 'unavailable'),
                    ('unsupported', modal.request(next_button), 'Unsupported')):
                with self.subTest(label=label):
                    choose.reset_mock()
                    for _ in range(2):
                        with self.assertRaisesRegex(client.BridgeOperationError, reason) as error:
                            self.bridge.call('installer_choose', params, request_id=label)
                        details = error.exception.failure
                        self.assertEqual(details['job_id'], label)
                        self.assertFalse(details['pending'])
                        self.assertIs(details['changes_may_have_occurred'], False)
                        self.assertEqual(details['install_job_id'], parent['job_id'])
                        self.assertEqual(details['next_read_only_check'],
                                         {'tool': 'mo2_job', 'params': {'job_id': parent['job_id']}})
                    choose.assert_called_once()
                    self.assertIs(self.owner.active_job, parent)
                    self.assertEqual(qt.dialogs.state(self.owner), initial)
                    self.assertEqual((next_button.clicks, option.clicks, option.sets), (0, 0, 0))
            result = self.bridge.call('installer_choose', modal.request(option, checked=True), request_id='valid')
            self.assertTrue(result['selection_applied'])
            self.assertEqual((option.clicks, option.checked, field.text()), (1, True, 'original'))
