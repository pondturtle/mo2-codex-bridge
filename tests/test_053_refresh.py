"""Clock-controlled Qt delivery + normal guarded operation entry points."""
import hashlib
import json
from unittest import TestCase
from unittest.mock import Mock, patch

import test_operation_fixes as fixtures
import test_priority_index_refresh as waits
from mo2_codex_bridge import job_store, managed_operations as managed


class Clock(TestCase):
    def setUp(self):
        self.owner = waits.NativeRefreshWaitTests().owner(repeat=False)
        self.api = self.owner.organizer
        self.api.refreshing = None
        self.now = 0
        self.enterContext(patch('time.monotonic', side_effect=lambda: self.now / 1000))
        self.schedule = [(200, 'finish')]
        self.timers = []
        self.loops = []
        self.after_finish = lambda: None
        self.enterContext(patch.dict(self.owner.wait_for_native_refresh.__globals__,
                                     QEventLoop=self.loop, QTimer=self.timer))

    def timer(self):
        timer = Mock()
        self.timers.append(timer)
        return timer

    def loop(self):
        loop = Mock()
        self.loops.append(loop)

        def run():
            timer = self.timers[-1]
            timer.setSingleShot.assert_called_once_with(True)
            for ms, command in self.schedule:
                self.now = ms
                if command == 'timer':
                    timer.timeout.connect.call_args.args[0]()
                elif command == 'finish':
                    self.api.finish()
                    self.after_finish()
                elif command == 'return':
                    break
                elif command == 'abort':
                    return -1
                else:
                    self.fail(command)

        loop.exec.side_effect = run
        return loop

    def refusal(self, decision='timeout', wait=None):
        with self.assertRaises(RuntimeError) as caught:
            (wait or self.owner.refresh_sync)()
        failure = caught.exception.bridge_failure
        facts = failure['refresh_wait']
        self.assertEqual(facts['outcome'], decision)
        self.assertEqual(facts['budget_ms'], 15000)
        self.assertFalse(self.owner._refresh_pending)
        return facts

    def test_early_then_in_time_rearms_without_repeating_the_request(self):
        self.schedule = [(30, 'timer'), (900, 'timer'), (14999, 'finish')]
        self.owner.refresh_sync()
        self.assertEqual(self.api.history, [('requested', True, None), ('finished', 'requested')])
        self.assertEqual(len(self.loops), 1)
        self.loops[0].quit.assert_called_once_with()
        self.assertEqual([x.args[0] for x in self.timers[0].start.call_args_list], [15000, 14970, 14100])

    def test_exact_budget_without_timer_expires(self):
        self.schedule = [(15000, 'finish')]
        facts = self.refusal()
        self.assertFalse(facts['timer_fired'])
        self.assertEqual(facts['callback_ms'], 15000)

    def test_callback_before_budget_and_late_native_unwind_expires(self):
        self.schedule = [(14999, 'finish'), (15100, 'return')]
        facts = self.refusal()
        self.assertEqual((facts['callback_ms'], facts['elapsed_ms']), (14999, 15100))

    def test_late_timer_and_callback_do_not_repeat_or_reenter(self):
        self.schedule = [(25, 'timer'), (15001, 'timer'), (15030, 'finish')]
        facts = self.refusal()
        self.assertEqual(facts['early_wakes'], 1)
        self.assertEqual(facts['first_timer_ms'], 25)
        self.assertGreaterEqual(facts['callback_ms'], 15000)
        self.loops[0].quit.assert_called_once_with()

    def test_early_timer_then_external_exit_does_not_restart_the_loop(self):
        self.schedule = [(25, 'timer'), (100, 'return')]
        facts = self.refusal('loop_exited')
        self.assertEqual(facts['early_wakes'], 1)
        self.api.finish()
        self.loops[0].quit.assert_not_called()
        self.assertEqual(len(self.loops), 1)

    def test_application_exit_after_callback_is_not_success(self):
        self.schedule = [(100, 'finish'), (101, 'abort')]
        self.assertTrue(self.refusal('loop_exited')['callback_observed'])
        self.assertEqual(len(self.loops), 1)

    def test_shutdown_inside_native_unwind_stops_work(self):
        self.after_finish = lambda: setattr(self.owner, 'stopping', True)
        self.assertTrue(self.refusal('stopping')['callback_observed'])
        self.assertEqual(len(self.loops), 1)

    def test_repeated_early_wakeups_fail_closed(self):
        self.schedule = [(20, 'timer')] * 33 + [(100, 'finish')]
        facts = self.refusal('timer_unreliable')
        self.assertEqual(facts['early_wakes'], 32)
        self.loops[0].quit.assert_called_once_with()

    def test_rearm_failure_cannot_escape_qt_slot(self):
        self.schedule = [(20, 'timer')]
        timer = self.timer()
        timer.start.side_effect = [None, RuntimeError('broken')]
        self.enterContext(patch.dict(self.owner.wait_for_native_refresh.__globals__, QTimer=lambda: timer))
        self.refusal('timer_unreliable')
        timer.stop.assert_called_once_with()

    def test_time_inside_native_request_and_subscription_consumes_budget(self):
        request, subscribe = self.api.refresh, self.api.onNextRefresh

        def send(save):
            request(save)
            self.now = 5000

        def register(callback, immediate):
            if self.api.refreshing:
                self.now += 4000
            return subscribe(callback, immediate)

        self.api.refresh, self.api.onNextRefresh = send, register
        self.schedule = [(15100, 'finish')]
        self.refusal()
        self.timers[0].start.assert_called_once_with(6000)

    def test_expired_synchronous_request_does_not_wait(self):
        request = self.api.refresh

        def send(save):
            request(save)
            self.now = 15000

        self.api.refresh = send
        self.refusal()
        self.assertEqual(self.api.history, [('requested', True, None)])
        self.assertFalse(self.timers)

    def test_immediate_idle_at_deadline_is_not_success(self):
        subscribe = self.api.onNextRefresh

        def register(callback, immediate):
            result = subscribe(callback, immediate)
            self.now = 15000
            return result

        self.api.onNextRefresh = register
        self.refusal(wait=self.owner.wait_for_native_idle)
        self.assertFalse(self.api.history)

    def test_post_confirmation_probe_must_also_be_timely(self):
        subscribe = self.api.onNextRefresh

        def register(callback, immediate):
            result = subscribe(callback, immediate)
            if self.api.history and self.api.history[-1][0] == 'finished':
                self.now = 15000
            return result

        self.api.onNextRefresh = register
        self.refusal()

    def fixture(self):
        f = fixtures.OperationFixture()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        self.owner.ops = f.ops
        f.ops.refresh = self.owner.refresh_sync
        f.ops.wait_for_native_idle = self.owner.wait_for_native_idle
        self.after_finish = f.refresh
        return f

    def install(self, f):
        f.new_specs = {'Timing.esp': dict(masters=['Master.esm'], master=False, light=True)}
        f.write_fixture_archive()
        return f.change('install_archive', archive=str(f.archive), name='Synthetic', active=True,
                        expected_sha256=hashlib.sha256(f.archive.read_bytes()).hexdigest())

    def test_late_rebuild_cannot_activate_a_real_staged_fixture(self):
        f = self.fixture()
        self.schedule = [(15100, 'finish')]
        with self.assertRaises(RuntimeError) as caught:
            self.install(f)
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['refresh_wait']['outcome'], 'timeout')
        self.assertEqual(failure['recovery_details']['stage'], 'rebuild-after-install')
        self.assertNotIn('Synthetic', f.organizer.ml.active)
        self.assertEqual(len(f.install_calls), 1)

    def cold_failure(self, activated):
        f = self.fixture()
        f.new_specs = {'Timing.esp': dict(masters=['Master.esm'], master=False, light=True)}
        f.write_fixture_archive()
        view = f.ops.snapshot()
        params = dict(archive=str(f.archive), name='Synthetic', active=True,
                      expected_sha256=hashlib.sha256(f.archive.read_bytes()).hexdigest(),
                      expected_profile=view['profile'], expected_revision=view['revision'])
        store = job_store.JobStore(f.ops.data)
        job = dict(job_id='cold-refresh', action='install_archive', status='running', params=params.copy())
        store.reserve(job, mutation=True)
        f.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
        request = self.api.refresh

        def send(save):
            request(save)
            if ('Synthetic' in f.organizer.ml.active) == activated:
                # The native callback has not arrived by expiry. Deliver it
                # only after the terminal failure has been reloaded.
                self.schedule = [(self.now + 25, 'timer'), (self.now + 15000, 'timer')]

        self.api.refresh = send
        with patch.object(f.organizer.ml, 'setActive', wraps=f.organizer.ml.setActive) as calls:
            with self.assertRaisesRegex(RuntimeError, 'timed out') as caught:
                f.ops.dispatch('install_archive', params.copy())
            error = caught.exception.bridge_failure
            job.update(status='failed', failure=error, padding='x' * job_store.RECEIPT_BYTES)
            store.complete(job)

            def cold():
                reopened = job_store.JobStore(f.ops.data)
                return job_store.public_job(reopened.lookup(job['job_id'], job['action'], params))

            receipt = cold()
            self.assertTrue(receipt['receipt_compacted'])
            self.assertEqual(receipt['status'], 'failed')
            self.assertEqual(receipt['backup_id'], error['backup_id'])
            self.assertEqual(receipt['failure']['refresh_wait'], error['refresh_wait'])
            self.assertEqual(receipt['failure']['refresh_wait']['early_wakes'], 1)
            details = receipt['failure']['recovery_details']
            self.assertEqual(details['staged_mod'], dict(name='Synthetic', active_when_staged=False))
            self.assertEqual(details['last_completed_step'], error['recovery_details']['completed_steps'][-1])
            self.assertNotIn('persisted', details)
            self.assertEqual(details['next_read_only_check']['params']['names'], ['Synthetic'])
            self.assertEqual('Synthetic' in f.organizer.ml.active, activated)
            self.assertNotIn(b'Timing.esp', (f.root / 'profile/plugins.txt').read_bytes())
            if activated:
                self.assertEqual(details['stage'], 'set-new-mod-active')
                self.assertEqual(details['last_completed_step'], dict(mod='Synthetic', active=True))
                self.assertEqual(details['observed_activation'], {'installed': dict(name='Synthetic', active=True)})
            else:
                self.assertEqual(details['stage'], 'rebuild-after-install')
                self.assertEqual(details['last_completed_step'], dict(installed='Synthetic'))
                self.assertNotIn('observed_activation', details)
            self.api.finish()
            self.after_finish()
            self.assertEqual(cold(), receipt)
            self.assertEqual(calls.call_count, int(activated))
            self.assertEqual(len(f.install_calls), 1)
            self.assertEqual(sum(event[0] == 'requested' for event in self.api.history), 1 + int(activated))

    def test_cold_compact_receipt_before_activation(self):
        self.cold_failure(False)

    def test_cold_compact_receipt_after_activation(self):
        self.cold_failure(True)

    def test_early_timer_and_timely_rebuild_activate_only_once(self):
        f = self.fixture()
        self.schedule = [(30, 'timer'), (300, 'finish')]
        original = self.api.refresh

        def request(save):
            original(save)
            if len(self.api.history) > 1:
                self.schedule = [(350, 'finish')]

        self.api.refresh = request
        with patch.object(f.organizer.ml, 'setActive', wraps=f.organizer.ml.setActive) as calls:
            self.assertTrue(self.install(f)['active'])
            calls.assert_called_once_with('Synthetic', True)
        self.assertEqual(len(f.install_calls), 1)
        self.assertEqual(sum(event[0] == 'requested' for event in self.api.history), 2)

    def test_withdrawal_after_settled_proof_blocks_the_saving_refresh(self):
        f = self.fixture()
        original = managed._Change.require_plugin_save

        def proof(change, *args, **kwargs):
            result = original(change, *args, **kwargs)
            if kwargs.get('settled'):
                f.ops.write_policy_guard = Mock(side_effect=RuntimeError('withdrawn'))
            return result

        with patch.object(managed._Change, 'require_plugin_save', proof):
            with self.assertRaisesRegex(RuntimeError, 'withdrawn') as caught:
                self.install(f)
        self.assertFalse(self.api.history)
        self.assertEqual(len(f.install_calls), 1)
        self.assertNotIn('Synthetic', f.organizer.ml.active)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])

    def test_policy_change_inside_last_idle_probe_blocks_request(self):
        f = self.fixture()
        subscribe = self.api.onNextRefresh
        create = self.enterContext(patch.object(f.organizer, 'createMod', wraps=f.organizer.createMod))

        def register(callback, immediate):
            result = subscribe(callback, immediate)
            if create.called:
                f.ops.write_policy_guard = Mock(side_effect=RuntimeError('withdrawn'))
            return result

        self.api.onNextRefresh = register
        with self.assertRaisesRegex(RuntimeError, 'withdrawn'):
            f.change('create_separator', name='Divider')
        create.assert_called_once()
        self.assertFalse(self.api.history)


class StructuralChanges(TestCase):
    def run_change(self, action, reason):
        f = fixtures.OperationFixture()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        obj, method = f.organizer.ml, 'removeMod'
        if action == 'create_separator':
            obj, method = f.organizer, 'createMod'
            params = {'name': 'Divider'}
        elif action == 'remove_empty_separator':
            params = {'mod': f.change('create_separator', name='Empty')['name']}
        else:
            f.make_disposable()
            params = {'mod': 'Disposable', 'acknowledge_shared_folder': True}

        native, refresh = getattr(obj, method), f.ops.refresh
        effects, stale = [], []
        snapshot = f.ops.snapshot

        def watch(*args, **kwargs):
            if effects:
                stale.append(True)
            return snapshot(*args, **kwargs)

        def returned(*args):
            result = native(*args)
            effects.append(method)
            if reason == 'policy':
                f.ops.write_policy_guard = Mock(side_effect=RuntimeError('withdrawn'))
            elif reason == 'removal':
                f.ops.removal_policy_guard = lambda: False
            elif reason == 'profile':
                f.organizer.profileName = lambda: 'Other'
            elif reason == 'launch':
                f.ops.running.add('Synthetic tool')
            elif reason == 'game':
                f.organizer.managedGame().gameShortName = lambda: 'Other'
            return result

        def rebuild():
            effects.append('refresh')
            return refresh()

        setattr(obj, method, returned)
        f.ops.snapshot, f.ops.refresh = watch, rebuild
        with self.assertRaises((RuntimeError, ValueError)) as caught:
            f.change(action, **params)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue(failure['recovery_details']['completed_steps'])
        self.assertEqual(effects, [method])
        self.assertFalse(stale)
        saved = f.ops.data / 'backups' / failure['backup_id'] / 'error.json'
        self.assertTrue(json.loads(saved.read_bytes())['model_refresh_required'])
        self.assertIn('structural_refresh_unconfirmed', f.ops.dispatch('status', {})['write_blockers'])
        with self.assertRaisesRegex(RuntimeError, 'unverified'):
            f.ops.dispatch('snapshot', {})
        self.assertFalse(stale)

    def test_create_permission_withdrawn(self):
        self.run_change('create_separator', 'policy')

    def test_separator_removal_permission_withdrawn(self):
        self.run_change('remove_empty_separator', 'policy')

    def test_mod_removal_permission_withdrawn(self):
        self.run_change('remove_mod', 'policy')

    def test_mod_removal_second_permission_withdrawn(self):
        self.run_change('remove_mod', 'removal')

    def test_changed_profile_stops_followup(self):
        self.run_change('remove_empty_separator', 'profile')

    def test_changed_game_stops_followup(self):
        self.run_change('remove_mod', 'game')

    def test_launch_stops_followup(self):
        self.run_change('create_separator', 'launch')
