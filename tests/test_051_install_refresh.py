"""Synthetic FOMOD. Native extraction, bridge refresh and activation are distinct."""
from contextlib import nullcontext
from hashlib import sha256
import json
import time
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

from test_051_install_budget import check_replay
import test_operation_fixes as fixtures
import test_priority_index_refresh as waits


class InstallCompletionTests(unittest.TestCase):
    def setUp(self):
        f = self.case = fixtures.OperationFixture()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        self.owner = waits.NativeRefreshWaitTests().owner(repeat=False)
        self.api = self.owner.organizer
        self.api.refreshing = None
        f.ops.wait_for_native_idle = self.owner.wait_for_native_idle
        f.ops.refresh = self.owner.refresh_sync
        self.move = self.enterContext(patch.object(
            f.organizer.ml, 'setPriority', wraps=f.organizer.ml.setPriority))
        self.activate = self.enterContext(patch.object(
            f.organizer.ml, 'setActive', wraps=f.organizer.ml.setActive))

        # Keep the actual BridgePlugin wait code. Deliver signals deterministically
        # and retain the original loop to detect a stale callback touching it.
        self.loops, self.timers = [], []
        self.timeout_for = None
        self.enterContext(patch.dict(self.owner.wait_for_native_refresh.__globals__,
                                     QEventLoop=self.new_loop, QTimer=self.new_timer))
        self.name = 'Fixture Stage'
        f.new_specs = {'Fixture.esp': dict(masters=['Master.esm'], master=False, light=False)}
        f.write_fixture_archive()
        assets = {f'meshes/model-{i}.nif': bytes([i]) for i in range(47)}
        with ZipFile(f.archive, 'a') as source:
            source.writestr('fomod/ModuleConfig.xml', '<config/>')
            source.writestr('fomod/info.xml', '<fomod/>')
            for path, data in assets.items():
                source.writestr(path, data)
        self.sha = sha256(f.archive.read_bytes()).hexdigest()

        def installed(name):
            root = f.root / 'mods' / name
            (root / 'meshes').mkdir()
            for path, data in assets.items():
                (root / path).write_bytes(data)
            self.api.refreshing = 'install'

        f.install_hook = installed
        f.ops.archive_installer = lambda: nullcontext({'fomod_approved_name': self.name})

    def new_timer(self):
        timer = Mock()
        self.timers.append(timer)
        return timer

    def new_loop(self):
        loop = Mock()
        self.loops.append(loop)

        def run():
            timer = self.timers[-1]
            timer.setSingleShot.assert_called_once_with(True)
            self.assertGreater(timer.start.call_args.args[0], 0)
            if self.api.refreshing == self.timeout_for:
                # The actual connected timeout slot, without a wall-clock sleep.
                with patch('time.monotonic', return_value=time.monotonic() + 15.1):
                    timer.timeout.connect.call_args.args[0]()
            else:
                self.finish()
            loop.quit.assert_called_once_with()

        loop.exec.side_effect = run
        return loop

    def finish(self):
        self.api.finish()
        # OrganizerCore::onDirectoryRefreshed updates lists after callbacks.
        self.case.refresh()

    def install(self, **params):
        return self.case.change('install_archive', archive=str(self.case.archive),
                                expected_sha256=self.sha, name=self.name, **params)

    def verify_stage(self):
        f = self.case
        self.assertEqual(f.install_calls, [(str(f.archive), self.name)])
        self.assertEqual(sha256(f.archive.read_bytes()).hexdigest(), self.sha)
        self.assertEqual(f.organizer.ml.active, {'A', 'B'})
        self.activate.assert_not_called()
        root = f.root / 'mods' / self.name
        with ZipFile(f.archive) as source:
            expected = {p: source.read(p) for p in source.namelist() if not p.startswith('fomod/')}
            self.assertEqual(len(source.namelist()), 51)
        self.assertEqual(len(expected), 49)
        actual = {p.relative_to(root).as_posix(): p.read_bytes()
                  for p in root.rglob('*') if p.is_file()}
        self.assertIn('meta.ini', actual)
        del actual['meta.ini']
        self.assertEqual(actual, expected)
        self.assertFalse(self.owner._refresh_pending)
        for timer in self.timers:
            timer.stop.assert_called_once_with()

    def partial(self, **params):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.install(**params)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        details = failure['recovery_details']
        self.assertEqual(details['staged_mod']['name'], self.name)
        self.assertEqual(details['completed_steps'], [{'installed': self.name}])
        self.assertFalse(details['automatic_rollback_attempted'])
        folder = self.case.ops.data / 'backups' / failure['backup_id']
        self.assertFalse((folder / 'result.json').exists())
        self.error_record = folder / 'error.json'
        self.assertEqual(json.loads(self.error_record.read_bytes())['recovery_details'], details)
        self.move.assert_not_called()
        self.verify_stage()
        return failure

    def test_deadline_then_late_callback_cannot_restart_or_complete_the_job(self):
        self.timeout_for = 'requested'
        failure = self.partial(active=False, priority=0)
        self.assertEqual(failure['reason'], 'install_refresh_unconfirmed')
        self.assertEqual(failure['refresh_phase'], 'completion')
        self.assertEqual(failure['recovery_details']['stage'], 'rebuild-after-install')
        self.assertIn('timed out', failure['message'])
        self.check_wait(failure, 'timeout', True, False, True)
        self.assertIn('Do not reinstall', failure['next_step'])
        self.assertEqual(self.api.history, [('finished', 'install'), ('requested', True, None)])
        original = self.error_record.read_bytes()
        profiles = self.case.root / 'profile'
        files = {path: path.read_bytes() for path in profiles.glob('*.txt')}
        self.finish()
        self.loops[-1].quit.assert_called_once_with()
        self.owner.wait_for_native_idle(wait=False)
        self.assertEqual(self.error_record.read_bytes(), original)
        self.assertEqual(files, {path: path.read_bytes() for path in profiles.glob('*.txt')})
        self.assertEqual(self.case.organizer.ml.order, ['A', 'B', self.name])
        self.move.assert_not_called()
        self.verify_stage()

    def test_idle_without_an_observed_rebuild_is_distinct_from_a_timeout(self):
        # Model a return to idle before the bridge can subscribe. An idle
        # indication alone cannot attest to which generation MO2 completed.
        request = self.api.refresh

        def synchronous(save):
            request(save)
            self.finish()

        self.api.refresh = synchronous
        failure = self.partial(active=False, priority=0)
        self.assertEqual(failure['reason'], 'install_refresh_unconfirmed')
        self.assertEqual(failure['refresh_phase'], 'completion')
        self.assertEqual(failure['recovery_details']['stage'], 'rebuild-after-install')
        self.assertIn('Could not observe', failure['message'])
        self.check_wait(failure, 'immediate_idle', False, True, False)
        self.assertEqual(len(self.timers), 1)  # Only the native install needed a wait.

    def test_native_install_wait_expired_before_requesting_a_rebuild(self):
        self.timeout_for = 'install'
        failure = self.partial(active=False, priority=0)
        self.assertEqual(failure['reason'], 'install_refresh_unconfirmed')
        self.assertEqual(failure['recovery_details']['stage'], 'wait-for-install-refresh')
        self.check_wait(failure, 'timeout', True, False, True)
        self.assertNotIn('refresh_phase', failure)
        self.assertEqual(self.api.history, [])

    def test_no_priority_staging_joins_native_refresh_without_another_request(self):
        result = self.install(active=False)
        self.assertTrue(result['installed'] and result['persisted'])
        self.assertFalse(result['payload_verified'])
        self.assertFalse(result['active'])
        self.assertEqual(self.api.history, [('finished', 'install')])
        self.move.assert_not_called()
        self.verify_stage()

    def test_observed_rebuild_allows_requested_priority_without_activation(self):
        result = self.install(active=False, priority=0)
        self.assertTrue(result['installed'] and result['persisted'])
        self.assertFalse(result['payload_verified'])
        self.assertFalse(result['active'])
        self.assertEqual(result['priority'], 0)
        self.assertEqual(self.case.organizer.ml.order, [self.name, 'A', 'B'])
        self.assertEqual(self.api.history[:3], [
            ('finished', 'install'), ('requested', True, None), ('finished', 'requested')])
        self.verify_stage()

    def test_matching_files_and_completed_rebuild_do_not_approve_fomod_activation(self):
        failure = self.partial(active=True)
        self.assertEqual(failure['reason'], 'unverified_payload_approval_required')
        self.assertEqual(self.api.history[-1], ('finished', 'requested'))


    def test_missing_callback_without_a_deadline_is_a_distinct_stop(self):
        subscribe = self.api.onNextRefresh

        def missing(callback, immediate):
            if self.api.refreshing == 'requested':
                return False
            return subscribe(callback, immediate)

        self.api.onNextRefresh = missing
        failure = self.partial(active=False, priority=0)
        self.assertEqual(failure['reason'], 'install_refresh_unconfirmed')
        self.assertEqual(failure['refresh_phase'], 'completion')
        self.assertEqual(failure['recovery_details']['stage'], 'rebuild-after-install')
        self.assertIn('callback is unavailable', failure['message'])
        self.check_wait(failure, 'callback_unavailable', False, False, False)
        self.assertEqual(len(self.timers), 1)
        self.assertEqual(self.api.history, [('finished', 'install'), ('requested', True, None)])

    def test_early_event_loop_exit_is_not_a_timer_expiry(self):
        # An application exit can return from exec() before the QTimer or
        # MO2 callback. The operation must stop but must not claim a timeout.
        new_loop = self.new_loop

        def loop():
            pending = new_loop()
            original = pending.exec.side_effect

            def execute():
                if self.api.refreshing == 'requested':
                    return 0
                return original()

            pending.exec.side_effect = execute
            return pending

        self.enterContext(patch.dict(self.owner.wait_for_native_refresh.__globals__, QEventLoop=loop))
        failure = self.partial(active=False, priority=0)
        self.assertEqual(failure['refresh_phase'], 'completion')
        self.assertEqual(failure['recovery_details']['stage'], 'rebuild-after-install')
        self.loops[-1].quit.assert_not_called()
        self.assertNotIn('timed out', failure['message'].lower(),
                         'The deadline did not fire and MO2 never called back.')

        self.check_wait(failure, 'loop_exited', True, False, False)

    def check_wait(self, failure, outcome, queued, observed, expired):
        check_replay(self, self.case, failure)
        wait = failure['refresh_wait']
        self.assertGreaterEqual(wait['elapsed_ms'], 0)
        expected = dict(outcome=outcome, queued=queued, callback_observed=observed,
                        timer_fired=expired, elapsed_ms=wait['elapsed_ms'], budget_ms=15000, early_wakes=0)
        if expired:
            expected['first_timer_ms'] = wait['first_timer_ms']
            self.assertGreaterEqual(wait['first_timer_ms'], 15000)
        if observed:
            expected['callback_ms'] = wait['callback_ms']
            self.assertGreaterEqual(wait['callback_ms'], 0)
        self.assertEqual(wait, expected)
        self.assertEqual(json.loads(self.error_record.read_bytes())['refresh_wait'], wait)

    def test_timer_and_late_delivery_on_same_native_stack_do_not_authorize_placement(self):
        old = self.new_loop

        def loop():
            pending = old()
            run = pending.exec.side_effect

            def execute():
                if self.api.refreshing == 'requested':
                    with patch('time.monotonic', return_value=time.monotonic() + 15.1):
                        self.timers[-1].timeout.connect.call_args.args[0]()
                run()

            pending.exec.side_effect = execute
            return pending

        self.enterContext(patch.dict(self.owner.wait_for_native_refresh.__globals__, QEventLoop=loop))
        failure = self.partial(active=False, priority=0)
        self.check_wait(failure, 'timeout', True, True, True)
