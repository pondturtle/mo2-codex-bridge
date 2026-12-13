"""Regression cases for plugin defaults, revoked jobs and setup size limits."""
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_04rc5_connection as connection
import test_stable_connector_setup as fixtures


class ConnectionBoundaries(unittest.TestCase):
    def setUp(self):
        self.case = connection.ConnectionTests()
        self.addCleanup(self.case.doCleanups)
        self.case.setUp()

    def test_declared_defaults_never_grant_a_write(self):
        with patch.object(self.case.fx.plugin.mobase, 'PluginSetting', lambda *args: args, create=True):
            settings = self.case.owner.settings()
        self.assertEqual([(key, value) for key, _, value in settings],
                         [('enabled', True), ('allow_changes', False), ('allow_permanent_removal', False)])
        self.assertTrue(all(type(value) is bool for _, _, value in settings))

    def test_even_an_incorrectly_retagged_job_cannot_dispatch(self):
        case = self.case
        case.start()
        client, sockets = case.fx._transport_connections()
        job_id = 'should-stay-denied'
        with sockets:
            self.assertEqual(client.submit('write_config', request_id=job_id)['status'], 'queued')
            case.disable()
            case.enable()
            self.assertGreater(case.owner.disable_epoch, 0)
            # Simulate a lost queue generation. The independent restart guard must still hold.
            case.owner.jobs[job_id]['_epoch'] = case.owner.disable_epoch
            case.owner.tick()
            receipt = client.job(job_id)
        self.assertEqual(receipt['status'], 'failed')
        self.assertTrue(receipt['receipt_recorded'])
        self.assertIn('restart MO2', receipt['failure']['message'])
        self.assertEqual(receipt['failure']['phase'], 'preflight')
        self.assertIs(receipt['failure']['changes_may_have_occurred'], False)
        case.owner.ops.dispatch.assert_not_called()


class SettingsBoundaries(unittest.TestCase):
    def test_over_limit_before_read_or_write(self):
        setup = fixtures.setup
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp).resolve()
            data = directory / 'config.json'
            data.write_bytes(b'{}')
            with (patch.object(setup, 'MAX_CONNECTOR_BYTES', 1),
                  patch.object(Path, 'read_bytes', side_effect=AssertionError('unexpected settings read')),
                  self.assertRaisesRegex(ValueError, 'Unexpected configuration file')):
                setup.read_settings(data, directory, utf8=True)
            self.assertEqual(data.read_bytes(), b'{}')
            with patch.object(setup, 'MAX_CONNECTOR_BYTES', 2):
                settings, original = setup.read_settings(data, directory, utf8=True)
            self.assertEqual(settings, {})
            self.assertEqual(original, setup.digest(b'{}'))
