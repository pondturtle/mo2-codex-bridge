"""Bound rename previews and keep durable, backup-free proof of identical toggles."""

from concurrent.futures import Future
import json
import queue
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from mo2_codex_bridge import mod_rename
from mo2_codex_bridge.job_store import JobStore
import test_bridge
import test_client_recovery
import test_planned_mod_rename


class RenameAdmissionTests(unittest.TestCase):
    setUp_base = test_bridge.BridgeTests.setUp
    setUp = test_planned_mod_rename.PlannedModRenameTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    preview = test_planned_mod_rename.PlannedModRenameTests.preview

    def assert_deferred(self, *, reason):
        with (patch.object(mod_rename, 'read_profiles', wraps=mod_rename.read_profiles) as profiles,
              patch.object(mod_rename, 'mod_tree', wraps=mod_rename.mod_tree) as inventory):
            result = self.preview()
        self.assertEqual((result.get('status'), result.get('reason')), ('deferred', reason))
        self.assertIsNone(result['plan_token'])
        self.assertTrue(result['blocked_reason'])
        self.assertEqual(result['expected_profile'], self.current.name)
        self.assertEqual(result['expected_revision'], self.ops.snapshot()['revision'])
        self.assertEqual(result['next_read_only_check'], {'action': 'preview_mod_change',
                                                         'params': {'action': 'rename_mod', **self.intent}})
        profiles.assert_not_called()
        inventory.assert_not_called()

    def test_running_application_defers_before_manifest_and_preserves_exact_retry(self):
        (self.original / 'synthetic.bin').write_bytes(b'x' * (2**20))
        self.ops.running.add('Fixture game.exe')
        self.assert_deferred(reason='game_or_tool_running')
        self.ops.running.clear()
        self.assertIsNotNone(self.preview()['plan_token'])

    def test_pending_storage_work_defers_before_manifest_and_allows_idle_retry(self):
        future = Future()
        self.ops.disk_work.optional_future = future
        self.assert_deferred(reason='disk_work_busy')
        future.set_result(None)
        result = self.preview()
        self.assertIsNotNone(result['plan_token'])
        self.assertGreaterEqual(result['file_count'], 3)

    def test_lightweight_placement_and_status_remain_available(self):
        self.ops.disk_work.reserve('remove_mod')
        try:
            result = self.ops.dispatch('preview_mod_change', {'action': 'place_mod', 'mod': 'B',
                                                               'anchor': 'A', 'position': 'after'})
            self.assertTrue(result['no_op'])
            self.assertIsNotNone(result['plan_token'])
            self.assertEqual(self.ops.dispatch('status', {})['disk_work']['priority_action'], 'remove_mod')
        finally:
            self.ops.disk_work.release()


class IdenticalActivationTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change
    setUpClass = classmethod(test_client_recovery.PluginRecoveryTests.setUpClass.__func__)

    def saved_lists(self):
        return {name: (self.root / 'profile' / name).read_bytes()
                for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt')}

    def test_repeated_already_satisfied_toggle_has_durable_audit_and_no_backups(self):
        expected = self.ops.snapshot()
        saved = self.saved_lists()
        owner = self.plugin_type()
        owner.data = self.ops.data
        owner.jobs = JobStore(owner.data, mutation_limit=0)
        owner.pending = queue.Queue(maxsize=64)
        owner.busy, owner.active_job = False, None
        owner.name = lambda: 'Isolated fixture bridge'
        owner.isActive = lambda: True
        owner.organizer = SimpleNamespace(pluginSetting=lambda *args: True)
        owner.ops = self.ops
        self.ops.link_job_backup = lambda folder: owner.jobs.link_backup(owner.active_job, folder)
        params = {'mod': 'A', 'active': True, 'expected_profile': expected['profile'],
                  'expected_revision': expected['revision']}
        requests = [{'action': 'set_mod_active', 'params': params, 'request_id': f'no-op-{i}'} for i in range(5)]
        with (patch.dict(owner.enqueue.__func__.__globals__, WRITE_ACTIONS={'set_mod_active'}),
              patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle,
              patch.object(self.ops, 'refresh', wraps=self.ops.refresh) as refresh):
            for request in requests:
                owner.enqueue(request)
                owner.tick()
                receipt = owner.get_job(request['request_id'])
                self.assertEqual(receipt['status'], 'done')
                self.assertEqual(receipt['result'].get('no_op'), True)
                self.assertTrue(receipt['result']['modlist_persisted'])
                self.assertEqual(receipt['result']['verified_mod_files'], ['modlist.txt'])
                self.assertIs(receipt['result']['changes_may_have_occurred'], False)
                self.assertNotIn('backup_id', receipt['result'])
            owner.jobs = JobStore(owner.data)
            replay = owner.enqueue(requests[0])
            self.assertEqual(replay['status'], 'done')
            self.assertTrue(owner.get_job(requests[0]['request_id'])['result']['no_op'])
            self.assertTrue(owner.pending.empty())
        toggle.assert_not_called()
        refresh.assert_not_called()
        self.assertEqual(self.ops.snapshot(), expected)
        self.assertEqual(self.saved_lists(), saved)
        self.assertFalse((owner.data / 'backups').exists())
        audit = [json.loads(row) for row in (owner.data / 'audit.jsonl').read_text(encoding='utf-8').splitlines()]
        self.assertEqual([row['job_id'] for row in audit], [request['request_id'] for request in requests])
        self.assertTrue(all(row['status'] == 'done' and row['backup_id'] is None for row in audit))

    def test_unchanged_toggle_refuses_displaced_saved_plugin_choice_before_backup(self):
        (self.root / 'profile/plugins.txt').write_text('# MO2\nChild.esp\n', encoding='utf-8')
        saved = self.saved_lists()
        before = self.ops.snapshot()
        with (patch.object(self.organizer.ml, 'setActive') as toggle,
              self.assertRaisesRegex(RuntimeError, 'Saved MO2 profile differs') as blocked):
            self.change('set_mod_active', mod='A', active=True)
        toggle.assert_not_called()
        self.assertFalse(blocked.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', blocked.exception.bridge_failure)
        self.assertFalse((self.ops.data / 'backups').exists())
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(self.saved_lists(), saved)

    def test_already_satisfied_state_with_revoked_permission_is_not_confirmed(self):
        before = self.ops.snapshot()
        saved = self.saved_lists()

        def refuse():
            raise RuntimeError('Fixture revoked write permission')

        self.ops.write_policy_guard = refuse
        with self.assertRaisesRegex(RuntimeError, 'revoked write permission') as blocked:
            self.change('set_mod_active', mod='A', active=True)
        self.assertFalse(blocked.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('backup_id', blocked.exception.bridge_failure)
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual(self.saved_lists(), saved)

    def test_changed_toggle_still_runs_native_setter_and_keeps_saved_backup(self):
        saved = self.saved_lists()
        with patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle:
            result = self.change('set_mod_active', mod='A', active=False)
        toggle.assert_called_once_with('A', False)
        self.assertFalse(result['active'])
        self.assertTrue(result['modlist_persisted'])
        self.assertNotIn('no_op', result)
        backup = self.ops.data / 'backups' / result['backup_id'] / 'saved-profile'
        self.assertEqual({name: (backup / name).read_bytes() for name in saved}, saved)

    def test_pending_native_save_can_settle_and_noop_keeps_the_approved_revision(self):
        disk = self.root / 'profile/modlist.txt'
        original = disk.read_bytes()
        disk.write_bytes(original.replace(b'+A', b'-A'))
        observed_wait = []

        def finish_native_save(check, timeout):
            observed_wait.append(timeout)
            disk.write_bytes(original)
            return check()

        self.ops.wait_until = finish_native_save
        result = self.change('set_mod_active', mod='A', active=True)
        self.assertTrue(result.get('no_op'))
        self.assertEqual(observed_wait, [5000])
        self.assertEqual(disk.read_bytes(), original)
        self.assertFalse((self.ops.data / 'backups').exists())
