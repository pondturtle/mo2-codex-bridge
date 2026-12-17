"""Launch safety with synthetic Windows and MO2 dispatch. No real process launches."""
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_0410_tracking as workers
from test_04rc4_panel import load_plugin
import test_priority_index_refresh as priority
from test_skse_exit import OTHER


class WorkerBurstTests(unittest.TestCase):
    setUp = workers.WorkerTests.setUp
    start = workers.WorkerTests.start
    finish = workers.WorkerTests.finish
    pending = workers.WorkerTests.pending
    clear = workers.WorkerTests.clear

    def burst(self, *, mismatch=False):
        self.start()
        for pid in range(50, 66):
            self.table.spawn(pid, pid + 100, OTHER)
        middle = self.table.spawn(76, self.game.pid, OTHER)
        worker = self.table.spawn(77, middle.pid, OTHER)
        names = self.table.snapshot()
        self.table.exit(middle)
        if mismatch:
            names[worker.pid] = (800, 'different.exe')
        with patch.object(self.table, 'snapshot', return_value=names):
            self.assertTrue(self.guard)
        self.assertNotIn(('pin', worker.pid), self.table.calls)
        return worker

    def test_only_intermediary_sample_survives_full_handle_budget(self):
        worker = self.burst()
        self.finish()
        self.pending(worker, 'between Windows snapshots')
        self.assertNotIn(('pin', worker.pid), self.table.calls)
        self.table.exit(worker)
        self.clear()

    def test_descendant_inherits_single_sample_after_early_finish(self):
        worker = self.burst()
        self.finish(early=True)
        child = self.table.spawn(78, worker.pid, OTHER)
        self.assertTrue(self.guard)
        self.table.exit(worker)
        self.pending(child, 'between Windows snapshots')
        self.table.exit(child)
        self.clear()

    def test_contradictory_toolhelp_worker_cannot_supply_a_link(self):
        self.burst(mismatch=True)
        self.finish()
        self.clear()


class PostRunTests(unittest.TestCase):
    def setUp(self):
        self.f = test_bridge.BridgeTests()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.addCleanup(self.f.tearDown)
        self.owner = load_plugin(self.f.root).BridgePlugin()
        self.owner.data = self.f.ops.data
        self.owner.ops = self.f.ops
        self.owner.ops.running = workers.RunningApplications(observer=workers.GenerationObserver())
        self.native = Mock()
        self.owner.organizer = self.native
        self.native.isPluginEnabled.return_value = True
        self.native.pluginSetting.return_value = True
        self.path = self.f.root / 'mods/A/options.ini'
        self.old = b'[Test]\r\nstate=before\r\n'
        self.new = b'[Test]\r\nstate=after\r\n'
        self.path.write_bytes(self.old)
        self.owner.finished_run(OTHER, 0)
        self.loop = priority.NativeRefreshWaitTests().owner(repeat=False)
        self.owner.wait_for_native_idle = Mock(side_effect=self.loop.wait_for_native_idle)

    def send(self, action):
        params = {}
        if action == 'write_config':
            before = self.f.ops.snapshot()
            params = dict(mod='A', path='options.ini', text=self.new.decode(),
                          expected_sha256=test_bridge.digest(self.old),
                          expected_profile='Test', expected_revision=before['revision'])
        job = self.owner.enqueue({'action': action, 'params': params})['job_id']
        self.owner.tick()
        return self.owner.get_job(job)

    def refuse(self):
        result = self.send('write_config')
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertEqual(result['status'], 'failed')
        self.assertFalse(result['failure']['changes_may_have_occurred'])
        self.assertFalse((self.owner.data / 'backups').exists())
        return result

    def test_tool_refresh_changes_revision_before_write(self):
        # MO2 reports finished before its directory callback and list update.
        finish = self.loop.organizer.finish
        def update():
            finish()
            self.f.organizer.ml.active.discard('A')
        with patch.object(self.loop.organizer, 'finish', side_effect=update):
            failed = self.refuse()
        self.assertIn('state changed', failed['error'])
        self.assertEqual(self.send('snapshot')['status'], 'done')
        self.owner.wait_for_native_idle.assert_called_once()

    def test_new_rebuild_blocks_write_recheck_then_accept_same_state(self):
        self.owner.wait_for_native_idle.side_effect = priority.NativeRefreshWaitTests().owner(repeat=True).wait_for_native_idle
        self.assertIn('another refresh', self.refuse()['error'])
        self.owner.wait_for_native_idle.side_effect = self.loop.wait_for_native_idle
        self.assertEqual(self.send('write_config')['status'], 'done')
        self.assertEqual(self.path.read_bytes(), self.new)
        self.assertEqual(self.owner.wait_for_native_idle.call_count, 2)

    def test_control_reads_remain_available_and_only_first_snapshot_waits(self):
        self.assertEqual(self.send('status')['status'], 'done')
        self.owner.wait_for_native_idle.assert_not_called()
        for _ in range(2):
            self.assertEqual(self.send('snapshot')['status'], 'done')
        self.owner.wait_for_native_idle.assert_called_once()

    def test_idle_directory_after_unlock_does_not_clear_a_live_launch(self):
        guard = self.f.ops.running
        guard.add(OTHER)
        refused = self.refuse()
        self.assertIn('Close the game', refused['error'])
        self.owner.wait_for_native_idle.assert_called_once()
        self.assertTrue(guard)
        guard.discard(OTHER)
        self.assertEqual(self.send('write_config')['status'], 'done')
        self.assertEqual(self.path.read_bytes(), self.new)

    def test_post_tool_wait_cannot_lose_new_finish(self):
        self.owner.wait_for_native_idle.side_effect = lambda: self.owner.finished_run(OTHER, 0)
        self.refuse()
        self.owner.wait_for_native_idle.side_effect = self.loop.wait_for_native_idle
        self.assertEqual(self.send('snapshot')['status'], 'done')
        self.assertEqual(self.owner.wait_for_native_idle.call_count, 2)

    def test_revoke_or_stop_while_awaiting_tool_refresh(self):
        for state in ('revoke','stop'):
            self.owner.finished_run(OTHER, 0)
            def interrupt():
                if state == 'revoke':
                    self.native.pluginSetting.return_value = False
                else:
                    self.owner.stopping = True
            self.owner.wait_for_native_idle.side_effect = interrupt
            self.refuse()
            self.native.pluginSetting.return_value = True
            self.owner.stopping = False
