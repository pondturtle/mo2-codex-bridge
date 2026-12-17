"""Observe dispatch and actual row reads separately from request admission."""
from unittest.mock import patch
import unittest

import test_050_launch as launch

READS = ({'exact': 'Child.esp'}, {'names': ['Child.esp', 'Master.esm']}, {'search': 'Child'},
         {'limit': 5}, None)


def measure(position, params):
    # Model 2.5.2 afterRun and onDirectoryRefreshed. A queued bridge tick
    # during the core task is a forced scheduling probe, not native evidence.
    case = launch.PostRunTests()
    try:
        case.setUp()
        owner = case.owner
        pl = case.f.organizer.pl
        loop = case.loop.organizer
        original_state = pl.state
        original_dispatch = owner.ops.dispatch
        timeline = ['finished_run']

        def state(name):
            if name == 'Child.esp':
                timeline.append('read-child')
            return original_state(name)

        def dispatch(*args):
            timeline.append('dispatch')
            return original_dispatch(*args)

        def tick():
            timeline.append('busy-tick' if owner.busy else 'tick')
            owner.tick()

        def core():
            timeline.append('clear-busy')
            # The core callback loads the new state, refreshes the indexes,
            # then saves before EXTERNAL callbacks. A wait can pump a timer.
            timeline.append('begin-core-update')
            if position in ('waiting', 'inside-core'):
                tick()
            pl.active.discard('Child.esp')
            pl.refresh_indexes()
            timeline.append('updated')
            pl.write_files()
            timeline.append('saved')

        def external():
            timeline.append('external')
            if position == 'external':
                tick()

        def complete():
            timeline.append('refreshLists')

        loop.callbacks.extend((core, external))
        request = ({'action': 'inventory', 'params': {'kind': 'plugins', **params}}
                   if params is not None else {'action': 'snapshot', 'params': {}})
        job = owner.enqueue(request)['job_id']
        timeline.append('submitted')
        with patch.object(pl, 'state', state), patch.object(owner.ops, 'dispatch', dispatch):
            # Put list completion after all queued observers, including
            # any bridge wait that enrolls after request submission.
            finish = loop.finish

            def finish_and_refresh():
                finish()
                complete()

            with patch.object(loop, 'finish', finish_and_refresh):
                if position == 'waiting':
                    tick()
                else:
                    loop.finish()
                    if position == 'after':
                        tick()
        reply = owner.get_job(job)
        child = None
        if reply['status'] == 'done':
            rows = reply['result']['items' if params is not None else 'plugins']
            child, = [v for v in rows if v['name'] == 'Child.esp']
        return dict(position=position, params=params, trace=timeline, status=reply['status'],
                    active=None if child is None else child['active'], actual='Child.esp' in pl.active,
                    waits=owner.wait_for_native_idle.call_count, pending=owner._tool_refresh is not None)
    finally:
        case.doCleanups()


class FirstReadTests(unittest.TestCase):
    def verify_position(self, position):
        for params in READS:
            with self.subTest(params=params):
                result = measure(position, params)
                trace = result['trace']
                self.assertEqual(result['status'], 'done')
                self.assertIs(result['active'], False)
                self.assertEqual(result['active'], result['actual'])
                self.assertFalse(result['pending'])
                self.assertEqual(result['waits'], 1)
                self.assertEqual(trace.count('dispatch'), 1)
                self.assertLess(trace.index('submitted'), trace.index('clear-busy'))
                self.assertLess(trace.index('saved'), trace.index('dispatch'))
                self.assertLess(trace.index('dispatch'), trace.index('read-child'))
                if position == 'waiting':
                    self.assertLess(trace.index('tick'), trace.index('clear-busy'))
                    self.assertLess(trace.index('busy-tick'), trace.index('updated'))
                if position == 'external':
                    self.assertLess(trace.index('external'), trace.index('read-child'))
                    self.assertLess(trace.index('read-child'), trace.index('refreshLists'))
                else:
                    self.assertLess(trace.index('refreshLists'), trace.index('read-child'))

    def test_waiting_tick_defers_row_until_callbacks_return(self):
        self.verify_position('waiting')

    def test_external_callback_follows_core_save(self):
        self.verify_position('external')

    def test_tick_after_lists_returned(self):
        self.verify_position('after')


class ModalReadTests(unittest.TestCase):
    setUp = launch.PostRunTests.setUp
    send = launch.PostRunTests.send

    def test_modal_during_discovery_cannot_publish_empty_inventory(self):
        # A core error dialog can open after MO2 clears its busy flag and
        # old rows but before the replacement indexes and lists are ready.
        owner = self.owner
        marker = owner._tool_refresh
        pl = self.f.organizer.pl
        old = pl.order.copy()
        pl.order.clear()
        application = type(owner).tick.__globals__['QApplication']
        with patch.object(application, 'activeModalWidget', return_value=object()):
            with patch.object(pl, 'pluginNames', wraps=pl.pluginNames) as names:
                for params in READS:
                    request = ({'action': 'inventory', 'params': {'kind': 'plugins', **params}}
                               if params is not None else {'action': 'snapshot', 'params': {}})
                    job = owner.enqueue(request)['job_id']
                    owner.tick()
                    result = owner.get_job(job)
                    self.assertEqual(result['status'], 'failed')
                    self.assertIn('dialog', result['error'])
                    self.assertEqual(result['failure']['phase'], 'preflight')
                    self.assertFalse(result['failure']['changes_may_have_occurred'])
                    self.assertIs(owner._tool_refresh, marker)
                names.assert_not_called()
            self.assertEqual(self.send('status')['status'], 'done')
            help_id = owner.enqueue({'action': 'action_help', 'params': {'action': 'inventory'}})['job_id']
            owner.tick()
            self.assertEqual(owner.get_job(help_id)['status'], 'done')
            self.assertIs(owner._tool_refresh, marker)
            owner.wait_for_native_idle.assert_not_called()
        pl.order[:] = old
        observed = self.send('snapshot')
        self.assertEqual(observed['status'], 'done')
        self.assertEqual([row['name'] for row in observed['result']['plugins']], old)
        owner.wait_for_native_idle.assert_called_once()
        self.assertIsNone(owner._tool_refresh)
        self.assertEqual(owner.get_job(job)['status'], 'failed')

    def test_modal_after_successful_wait_does_not_add_a_general_snapshot_gate(self):
        self.assertEqual(self.send('snapshot')['status'], 'done')
        with patch.object(type(self.owner).tick.__globals__['QApplication'], 'activeModalWidget',
                          return_value=object()):
            self.assertEqual(self.send('snapshot')['status'], 'done')
        self.owner.wait_for_native_idle.assert_called_once()
