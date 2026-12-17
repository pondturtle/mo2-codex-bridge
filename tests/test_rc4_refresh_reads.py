"""MO2 can report idle during both passes over the plugin list after a tool exit."""
import unittest
from unittest.mock import Mock, patch

import test_050_launch as launch
from test_rc3_read_timing import READS


class NestedRefreshReads(unittest.TestCase):
    send = launch.PostRunTests.send

    def setUp(self):
        launch.PostRunTests.setUp(self)
        self.owner.timer = Mock()
        self.depth = self.owner.timer.thread.return_value.loopLevel
        self.depth.return_value = 2

    def test_nested_nonmodal_tick_cannot_publish_incomplete_lists(self):
        owner = self.owner
        marker = owner._tool_refresh
        pl = self.f.organizer.pl
        order = pl.order.copy()
        pl.order.clear()
        with patch.object(pl, 'pluginNames', wraps=pl.pluginNames) as names:
            with patch.object(owner.ops, 'dispatch', wraps=owner.ops.dispatch) as dispatch:
                for params in READS:
                    with self.subTest(params=params):
                        request = ({'action': 'inventory', 'params': {'kind': 'plugins', **params}}
                                   if params is not None else {'action': 'snapshot', 'params': {}})
                        job = owner.enqueue(request)['job_id']
                        owner.tick()
                        first = owner.get_job(job)
                        self.assertEqual(first['status'], 'failed')
                        self.assertIn('after tool exit', first['error'])
                        self.assertEqual(first['failure']['phase'], 'preflight')
                        self.assertFalse(first['failure']['changes_may_have_occurred'])
                        self.assertIs(owner._tool_refresh, marker)
                dispatch.assert_not_called()
            names.assert_not_called()
        owner.wait_for_native_idle.assert_not_called()
        pl.order[:] = order
        self.depth.return_value = 1
        snapshot = self.send('snapshot')
        self.assertEqual(snapshot['status'], 'done')
        self.assertEqual([row['name'] for row in snapshot['result']['plugins']], order)
        self.assertIsNone(owner._tool_refresh)
        self.assertEqual(owner.get_job(job), first)
        owner.wait_for_native_idle.assert_called_once()

    def test_nested_write_stops_before_mutation_and_status_remains_available(self):
        marker = self.owner._tool_refresh
        self.depth.return_value = 3
        self.assertEqual(self.send('status')['status'], 'done')
        self.depth.assert_not_called()
        result = self.send('write_config')
        self.assertEqual(self.path.read_bytes(), self.old)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(result['failure']['phase'], 'preflight')
        self.assertFalse(result['failure']['changes_may_have_occurred'])
        self.assertIs(self.owner._tool_refresh, marker)
        self.owner.wait_for_native_idle.assert_not_called()

    def test_main_loop_checks_once_and_ordinary_reads_do_no_extra_work(self):
        self.depth.return_value = 1
        self.assertEqual(self.send('snapshot')['status'], 'done')
        self.depth.assert_called_once_with()
        self.depth.side_effect = AssertionError('ordinary read checked Qt depth')
        for _ in range(2):
            self.assertEqual(self.send('snapshot')['status'], 'done')
        self.owner.wait_for_native_idle.assert_called_once()

    def test_lost_timer_during_exit_does_not_consume_refresh(self):
        marker = self.owner._tool_refresh
        self.depth.side_effect = RuntimeError('deleted Qt object')
        result = self.send('snapshot')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('deleted Qt object', result['error'])
        self.assertIs(self.owner._tool_refresh, marker)
        self.owner.wait_for_native_idle.assert_not_called()

