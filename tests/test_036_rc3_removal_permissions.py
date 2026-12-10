"""Exercise the permanent removal opt-in through the ordinary connector boundary."""

from unittest import TestCase
from unittest.mock import Mock, patch

import test_client_recovery as recovery_tests
from client import BridgeOperationError
from mo2_codex_bridge.job_store import WritePermissionDenied
from mo2_codex_bridge.operations import Operations


class PermanentRemovalPermissionTests(TestCase):
    setUpClass = classmethod(recovery_tests.PluginRecoveryTests.setUpClass.__func__)
    tearDown = recovery_tests.PluginRecoveryTests.tearDown
    _transport_connections = recovery_tests.PluginRecoveryTests._transport_connections

    def setUp(self):
        recovery_tests.PluginRecoveryTests.setUp(self)
        self.enterContext(patch.dict(self.owner.enqueue.__func__.__globals__,
                                     WRITE_ACTIONS={'remove_mod', 'install_archive', 'remove_empty_separator'}))
        self.settings = {'allow_changes': True}
        self.owner.organizer.pluginSetting = lambda _name, key: self.settings.get(key)

    def queue(self, action, job_id):
        return self.owner.enqueue({'action': action, 'request_id': job_id, 'params': {}})

    def test_only_both_explicit_booleans_allow_new_removal(self):
        for index, (general, removal) in enumerate(((False, False), (False, True), (True, False), (True, None),
                                                    (True, 1), (True, 'true'), (1, True))):
            self.settings.update(allow_changes=general, allow_permanent_removal=removal)
            job_id = f'refused-{index}'
            with self.subTest(general=general, removal=removal), self.assertRaises(WritePermissionDenied):
                self.queue('remove_mod', job_id)
            self.assertIsNone(self.owner.get_job(job_id))
        self.assertTrue(self.owner.pending.empty())
        self.assertFalse((self.owner.data / 'mutation-receipts').exists())

        self.settings.update(allow_changes=True, allow_permanent_removal=True)
        self.assertEqual(self.queue('remove_mod', 'approved-removal')['status'], 'queued')
        self.assertEqual(self.owner.pending.qsize(), 1)

    def test_old_default_allows_other_writes_and_returns_definite_removal_refusal(self):
        client, connections = self._transport_connections()
        with connections, self.assertRaises(BridgeOperationError) as denied:
            client.submit('remove_mod', {'mod': 'Fixture'})
        self.assertEqual(denied.exception.failure['error_code'], 'write_permission_denied')
        self.assertFalse(denied.exception.failure['attempt_submitted'])
        self.assertFalse(denied.exception.failure['changes_may_have_occurred'])
        self.assertIn('Permanent mod removal', str(denied.exception))
        self.assertFalse((self.owner.data / 'mutation-receipts').exists())
        self.assertEqual(self.queue('install_archive', 'ordinary-install')['status'], 'queued')
        self.assertEqual(self.queue('remove_empty_separator', 'ordinary-separator')['status'], 'queued')

    def test_revocation_after_queue_refuses_before_reading_or_saving_profile(self):
        ops = Operations(None, None, self.owner.data, None)
        ops.removal_policy_guard = lambda: self.settings.get('allow_permanent_removal')
        ops.snapshot = Mock(side_effect=AssertionError('Refused removal must stop before snapshot'))
        self.owner.ops = ops
        self.settings['allow_permanent_removal'] = True
        self.assertEqual(self.queue('remove_mod', 'queued-removal')['status'], 'queued')
        self.settings['allow_permanent_removal'] = False
        self.owner.tick()
        ops.snapshot.assert_not_called()
        job = self.owner.get_job('queued-removal')
        self.assertEqual(job['status'], 'failed')
        self.assertEqual(job['failure']['reason'], 'permanent_removal_disabled')
        self.assertFalse(job['failure']['changes_may_have_occurred'])
        self.assertFalse((self.owner.data / 'backups').exists())
        self.assertTrue(job['receipt_recorded'])
