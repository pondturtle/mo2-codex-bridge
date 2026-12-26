"""Lost toggle reply, independent caller and later native save. No listener or Qt."""
from hashlib import sha256
import json
import unittest
from unittest.mock import patch

import test_051_toggle
import test_04rc4_panel
from client import BridgeClient, BridgePendingError
import mcp_server
from mo2_codex_bridge import job_store


class PartialReceiptTests(unittest.TestCase):
    def setUp(self):
        fixture = self.fx = test_051_toggle.DisabledPluginPersistence()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.addCleanup(fixture.doCleanups)
        panel = self.panel = test_04rc4_panel.PanelTests()
        panel.setUp()
        self.addCleanup(panel.doCleanups)
        owner = self.owner = panel.owner
        owner.ops = fixture.ops
        owner.data = fixture.ops.data
        owner.jobs = job_store.JobStore(owner.data)
        owner.ops.link_job_backup = lambda folder: owner.jobs.link_backup(owner.active_job, folder)
        self.setter = self.enterContext(patch.object(fixture.ml, 'setActive', wraps=fixture.ml.setActive))
        for name in ('setState', 'setPriority', 'setLoadOrder'):
            self.enterContext(patch.object(fixture.pl, name, side_effect=AssertionError(name)))

    def client(self, *, lost=False, compact=False):
        def request(path, body=None):
            if path == '/rpc':
                receipt = self.owner.enqueue(body)
                if compact:
                    self.owner.jobs[receipt['job_id']]['padding'] = 'x' * job_store.RECEIPT_BYTES
                self.owner.tick()
                if lost:
                    raise TimeoutError('Lost submission reply')
                return receipt
            self.assertTrue(path.startswith('/jobs/'))
            return self.owner.get_job(path.split('/')[-1])

        client = BridgeClient(str(self.fx.root))
        client.request = request
        return client

    def toggle(self, client):
        self.fx.ops.dispatch('status', {})
        target = {'mod': 'B', 'active': False}
        plan = self.fx.ops.dispatch('preview_mod_change', {'action': 'set_mod_active', **target})
        before = self.fx.ops.dispatch('snapshot', {'compact': True})
        params = dict(target, expected_profile=before['profile'], expected_revision=before['revision'],
                      plan_token=plan['plan_token'])
        return client.call('set_mod_active', params, request_id='sole-provider')

    def inspect_job(self, client, key):
        response = mcp_server.dispatch({'method': 'tools/call', 'params': {
            'name': 'mo2_job', 'arguments': {'job_id': key, 'compact': True}}}, client)
        self.assertFalse(response.get('isError'), response)
        return json.loads(response['content'][0]['text'])

    def recover(self, compact):
        with self.assertRaises(BridgePendingError) as lost:
            self.toggle(self.client(lost=True, compact=compact))
        key = lost.exception.job_id
        self.assertEqual(key, 'sole-provider')
        self.panel.settings['allow_changes'] = False
        self.owner.jobs = job_store.JobStore(self.owner.data)
        reader = self.client()
        job = self.inspect_job(reader, key)
        self.assertEqual((job['job_id'], job['action'], job['status']), (key, 'set_mod_active', 'done'))
        self.assertEqual((job['completion']['outcome'], job['completion']['saved']), ('partial', 'modlist_only'))
        result = job['result']
        self.assertEqual((result['job_id'], result['mod'], result['active']), (key, 'B', False))
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(result['verified_mod_files'], ['modlist.txt'])
        self.assertFalse(result['plugin_lists_verified'])
        self.assertEqual(result['verified_plugin_files'], [])
        self.assertEqual(result['reason'], 'saved_only_inactive_plugins')
        self.assertIn('plugins.txt and loadorder.txt', result['warning'])
        self.assertEqual(result['residual_inactive_plugins'],
                         {'count': 1, 'examples': [self.fx.plugin], 'omitted': 0})
        backup = self.owner.data / 'backups' / result['backup_id']
        journal = (backup / 'result.json').read_bytes()
        self.assertEqual(json.loads(journal)['result']['warning'], result['warning'])
        self.assertEqual(result.get('receipt_compacted', False), compact)
        if compact:
            self.assertEqual(result['receipt_details'], {'backup_id': backup.name, 'file': 'result.json'})
            self.assertEqual(result['receipt_details_sha256'], sha256(journal).hexdigest())
        receipt = job_store.receipt_path(self.owner.jobs.root, key)
        raw = receipt.read_bytes()
        check = result['next_read_only_check']
        self.assertEqual(check, {'action': 'profile_state_diff',
                                 'params': {'expected_profile': 'Test', 'compact': True}})
        stale = reader.call(**check)
        self.assertEqual(stale['status'], 'different')
        self.assertEqual(stale['files']['modlist.txt']['status'], 'match')
        for name in self.fx.files:
            self.assertEqual(stale['files'][name]['counts'], {'saved_only': 1})
            self.assertEqual(stale['files'][name]['examples'][0]['name'], self.fx.plugin)
        row = reader.call('inventory', {'kind': 'mods', 'exact': result['mod'], 'compact': True})
        self.assertEqual(row['profile'], check['params']['expected_profile'])
        self.assertIs(row['items'][0]['active'], False)
        self.assertIn(b'-B', self.fx.saved()['modlist.txt'])
        with self.assertRaises(job_store.WritePermissionDenied):
            self.owner.enqueue({'action': 'set_mod_active', 'request_id': 'another-write'})
        self.assertEqual(self.fx.saved(), self.fx.retained)
        self.fx.pl.write_files()  # Simulate the later native save, outside the bridge.
        current = reader.call(**check)
        self.assertEqual(current['revision'], stale['revision'])
        self.assertEqual(current['status'], 'match')
        for name in self.fx.files:
            self.assertNotIn(self.fx.plugin.encode(), self.fx.saved()[name])
        self.assertEqual(self.inspect_job(reader, key), job)
        self.assertEqual(receipt.read_bytes(), raw)
        self.assertEqual((backup / 'result.json').read_bytes(), journal)
        self.setter.assert_called_once_with('B', False)
        self.assertTrue(self.owner.pending.empty())

    def test_full_handoff(self):
        self.recover(False)

    def test_compacted_handoff(self):
        self.recover(True)

    def test_direct_reply_and_different_profile(self):
        result = self.toggle(self.client())
        self.assertEqual(result['job_id'], 'sole-provider')
        check = result['next_read_only_check']
        with patch.object(self.fx.organizer, 'profileName', return_value='Other'):
            with self.assertRaisesRegex(ValueError, 'state changed'):
                self.fx.ops.dispatch(check['action'], check['params'])
        self.assertEqual(self.fx.saved(), self.fx.retained)
        self.setter.assert_called_once_with('B', False)

    def test_compaction_preserves_long_names_and_omissions(self):
        result = self.toggle(self.client())
        result['mod'] = '界' * 144
        names = ['界' * 120 + str(i) + '.esp' for i in range(5)]
        result['residual_inactive_plugins'] = {'count': 8, 'examples': names, 'omitted': 3}
        compact = job_store._compact_result('set_mod_active', result)
        self.assertEqual(compact['mod'], result['mod'])
        self.assertEqual(compact['residual_inactive_plugins'], result['residual_inactive_plugins'])
