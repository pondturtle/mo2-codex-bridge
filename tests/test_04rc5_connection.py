"""MO2 2.5.2 routes the plugin switch separately from the two write permissions."""
from pathlib import Path
from threading import Event
import unittest
from unittest.mock import Mock, patch

import test_04rc4_panel as panel
import test_bridge
import test_dialogs_safety as qt
from client import BridgeOperationError
from mo2_codex_bridge import config_recovery, job_store
from mo2_codex_bridge.common import digest, snapshot_revision
from mo2_codex_bridge.running_apps import RunningApplications


class ConnectionTests(unittest.TestCase):
    def setUp(self):
        self.fx = panel.PanelTests()
        self.fx.setUp()
        self.addCleanup(self.fx.doCleanups)
        self.owner = self.fx.owner
        self.native = True
        self.fx.settings.pop('enabled')
        self.fx.organizer.isPluginEnabled.side_effect = lambda name: self.native
        self.off = self.fx.organizer.onPluginDisabled.call_args.args[1]
        self.on = self.fx.organizer.onPluginEnabled.call_args.args[1]
        self.start = lambda: self.fx.start(self.fx.window)
        self.owner.ops.running = RunningApplications(observer=object())

    def disable(self):
        self.native = False
        self.off()

    def enable(self):
        self.native = True
        self.on()

    def test_reserved_setting_ignored_in_both_directions(self):
        self.fx.organizer.pluginSetting.side_effect = AssertionError('ordinary Enabled read')
        self.native = False
        self.start()
        self.fx.organizer.isPluginEnabled.assert_called_once_with(self.owner.name())
        self.fx.plugin.LocalTransport.assert_not_called()
        self.assertFalse(self.fx.session.exists())
        self.enable()
        self.start()
        self.assertFalse(self.fx.session.exists())
        self.assertFalse(self.owner.connection_allows_write())

    def test_native_disable_before_publication_closes_partial_listener_and_timers(self):
        self.fx.organizer.isPluginEnabled.side_effect = [True, False, False]
        timers = [Mock(), Mock()]
        self.fx.plugin.QTimer.side_effect = list(timers)
        with patch.object(self.fx.plugin, 'publish_session') as publish:
            self.start()
            self.fx.plugin.QTimer.singleShot.call_args.args[1]()
        publish.assert_not_called()
        self.fx.plugin.LocalTransport.return_value.close.assert_called_once()
        self.fx.plugin.NexusDownloads.return_value.close.assert_called_once()
        for timer in timers:
            timer.stop.assert_called_once()
            timer.deleteLater.assert_called_once()
        self.assertTrue(self.owner.start_disabled)
        self.assertFalse(self.fx.session.exists())

    def test_no_new_read_or_write_with_native_disable_and_stale_true_preference(self):
        self.fx.organizer.pluginSetting.side_effect = lambda *_: True
        self.start()
        self.assertTrue(self.owner.connection_allows_write())
        client, sockets = self.fx._transport_connections()
        # Even if the event hasn't arrived, admission queries MO2 itself.
        self.native = False
        with sockets:
            for action in ('status', 'installer_state', 'installer_choose', 'write_config', 'remove_mod'):
                with self.subTest(action=action), self.assertRaises(BridgeOperationError) as err:
                    client.submit(action)
                self.assertIs(err.exception.failure['attempt_submitted'], False)
        self.assertTrue(self.owner.pending.empty())
        self.assertFalse(self.owner.jobs.root.exists())
        self.owner.ops.dispatch.assert_not_called()
        self.fx.plugin.dialogs.state.assert_not_called()
        self.fx.plugin.dialogs.choose.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, 'stopped'):
            self.owner.before_native_write()

    def test_off_on_during_queue_cannot_revive_old_read_or_write_or_change_receipt(self):
        self.start()
        client, sockets = self.fx._transport_connections()
        with sockets:
            for action in ('status', 'write_config'):
                self.assertEqual(client.submit(action, request_id=action.replace('_', '-'))['status'], 'queued')
            self.disable()
            self.enable()
            self.assertEqual(client.submit('status', request_id='new')['status'], 'queued')
            for name in ('status', 'write-config'):
                self.owner.tick()
                failed = client.job(name)
                self.assertEqual(failed['status'], 'failed')
                self.assertIs(failed['failure']['changes_may_have_occurred'], False)
                self.assertEqual(failed['failure']['phase'], 'preflight')
            self.owner.ops.dispatch.assert_not_called()
            self.assertTrue(failed['receipt_recorded'])
            self.assertEqual(client.submit('write_config', request_id='write-config')['status'], 'failed')
            self.assertEqual(client.job('write-config'), failed)
            self.assertEqual(job_store.JobStore(self.owner.data).get('write-config')['status'], 'failed')
            with self.assertRaises(BridgeOperationError) as denied:
                client.submit('write_config')
            self.assertIn('restart MO2', str(denied.exception))
            self.owner.tick()
            self.assertEqual(client.job('new')['status'], 'done')
            self.owner.ops.dispatch.assert_called_once_with('status', {})
            self.assertEqual(self.fx.plugin.LocalTransport.call_count, 1)

    def test_multiple_cycles_cancel_only_older_pending_work(self):
        self.start()
        for i in range(3):
            self.owner.enqueue({'action': 'status', 'request_id': str(i)})
            self.disable()
            self.enable()
        for i in range(3):
            self.owner.tick()
            self.assertEqual(self.owner.get_job(str(i))['status'], 'failed')
        self.owner.ops.dispatch.assert_not_called()
        self.owner.enqueue({'action': 'status', 'request_id': 'current'})
        self.owner.tick()
        self.assertEqual(self.owner.get_job('current')['status'], 'done')

    def test_immediate_controls_and_quick_install_do_not_restart_on_reenable(self):
        self.start()
        self.owner.busy = self.owner.archive_native_active = True
        self.owner.service_active_work()
        self.fx.plugin.dialogs.accept_quick_install.assert_called_once_with(self.owner)
        self.disable()
        self.owner.service_active_work()
        self.enable()
        self.owner.service_active_work()
        self.assertEqual(self.fx.plugin.dialogs.accept_quick_install.call_count, 1)
        with self.assertRaisesRegex(job_store.WritePermissionDenied, 'restart MO2'):
            self.owner.enqueue({'action': 'installer_choose'})
        self.fx.plugin.dialogs.choose.assert_not_called()

    def test_real_installer_policy_revocation_at_last_validation(self):
        self.start()
        modal = qt.InstallerChoiceTests()
        modal.setUp()
        self.addCleanup(modal.tearDown)
        modal.owner.connection_allows_write = self.owner.connection_allows_write
        button = qt.Button('nextBtn')
        modal.dialog.populate([button])
        request = modal.request(button)
        original = qt.dialogs.state
        def read(owner):
            if states.call_count == 2:
                self.disable()
                self.enable()
            return original(owner)
        with patch.object(qt.dialogs, 'state', side_effect=read) as states:
            with self.assertRaisesRegex(ValueError, 'disabled') as err:
                qt.dialogs.choose(modal.owner, request)
            self.assertEqual(states.call_count, 2)
        self.assertFalse(err.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(button.clicks, 0)
        self.assertIs(qt.Application.dialog, modal.dialog)

    def test_permission_preferences_do_not_invalidate_launch_coverage(self):
        self.start()
        for allow in (False, True):
            self.fx.settings.update(allow_changes=allow, allow_permanent_removal=True)
            self.assertEqual(self.fx.caption(), 'Connection ready')
            if allow:
                self.owner.before_native_write()
            else:
                with self.assertRaisesRegex(RuntimeError, 'disabled in MO2'):
                    self.owner.before_native_write()
        self.assertFalse(self.owner.ops.running)
        self.assertEqual(self.owner.disable_epoch, 0)

    def test_hot_status_explains_restart_independently_of_saved_permissions(self):
        self.start()
        ops = self.real_ops()
        self.fx.settings['allow_permanent_removal'] = True
        self.assertTrue(ops.status({}, None)['effective_permanent_removal'])
        self.disable()
        self.enable()
        current = ops.status({}, None)
        self.assertIn('restart_after_plugin_disable', current['write_blockers'])
        self.assertIn('restart_after_plugin_disable', current['removal_blockers'])
        self.assertIn('restart MO2', current['running_application_tracking']['uncertainty'])
        self.assertTrue(current['allow_changes'])
        self.assertTrue(current['allow_permanent_removal'])
        self.assertFalse(current['effective_permanent_removal'])
        self.assertIn('restart MO2', self.fx.caption())
        self.assertTrue(ops.running)

    def test_existing_uncertainty_is_not_lost_on_disable(self):
        self.start()
        running = self.owner.ops.running
        running.global_uncertainty = 'independent observation failure'
        running.add('earlier.exe')
        self.disable()
        self.enable()
        self.assertEqual(running.global_uncertainty, 'independent observation failure')
        self.assertIn('earlier.exe', list(running))
        self.assertFalse(self.owner.connection_allows_write())

    def test_active_inspection_and_catalog_are_interrupted_once_on_disable(self):
        self.start()
        self.owner.active_staged_inspection = Event()
        nexus = self.owner.ops.nexus
        self.disable()
        self.assertTrue(self.owner.active_staged_inspection.is_set())
        self.assertFalse(self.owner.isActive())
        nexus.cancel_archive_reads.assert_called_once_with()
        nexus.cancel_catalog_reads.assert_called_once_with()
        nexus.close.assert_not_called()
        self.enable()
        self.assertFalse(self.owner.connection_allows_write())

    def test_interruption_error_does_not_restore_writes_or_echo_private_details(self):
        self.start()
        self.owner.ops.nexus.cancel_archive_reads.side_effect = RuntimeError('private user data')
        self.disable()
        self.enable()
        self.owner.ops.nexus.cancel_catalog_reads.assert_called_once_with()
        self.assertNotIn('private user data', (self.owner.data / 'cancel-error.json').read_text())
        self.assertFalse(self.owner.connection_allows_write())

    def test_unknown_state_during_request_fails_closed_even_after_recovery(self):
        self.start()
        self.native = None
        self.assertFalse(self.owner.connection_allows_write())
        self.native = True
        self.assertTrue(self.owner.isActive())
        self.assertFalse(self.owner.connection_allows_write())
        with self.assertRaises(job_store.WritePermissionDenied):
            self.owner.enqueue({'action': 'write_config'})

    def test_missing_disable_hook_cannot_leave_live_listener(self):
        for failure in (False, RuntimeError('unsupported event')):
            with self.subTest(event=failure):
                bridge = self.fx.plugin.BridgePlugin()
                org = Mock()
                org.isPluginEnabled.return_value = True
                org.onPluginDisabled.side_effect = [failure]
                self.assertTrue(bridge.init(org))
                self.addCleanup(bridge.stop)
                org.onUserInterfaceInitialized.assert_not_called()
                bridge.start(self.fx.window)
                self.assertIn('Cannot monitor', bridge.owner_error)
        self.fx.plugin.LocalTransport.assert_not_called()

    def test_signals_after_shutdown_do_not_republish_or_write(self):
        self.start()
        self.fx.caption()
        self.owner.stop()
        self.disable()
        self.enable()
        self.assertFalse(self.fx.session.exists())
        self.assertFalse(self.owner.connection_allows_write())
        self.assertIn('stopped', self.fx.caption())
        self.fx.plugin.LocalTransport.assert_called_once()

    def real_ops(self):
        fixture = test_bridge.BridgeTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        self.addCleanup(fixture.tearDown)
        ops = fixture.ops
        self.addCleanup(ops.archive_verifier.close)
        for key in ('running', 'permission_probe', 'removal_policy_guard', 'write_policy_guard', 'nexus'):
            setattr(ops, key, getattr(self.owner.ops, key))
        self.owner.ops = ops
        return ops

    def test_real_configuration_replacement_revoked_after_temp_file_flush(self):
        self.start()
        ops = self.real_ops()
        path = Path(ops.o.modsPath()) / 'A/options.ini'
        path.write_bytes(b'old')
        before = ops.snapshot()
        params = dict(expected_profile=before['profile'], expected_revision=before['revision'],
                      mod='A', path='options.ini', text='new', expected_sha256=digest(b'old'))
        real = config_recovery.atomic_write
        def inject(file, data, *, before_replace):
            def checkpoint():
                self.disable()
                self.enable()
                before_replace()
            real(file, data, before_replace=checkpoint)
        with patch.object(config_recovery, 'atomic_write', side_effect=inject):
            self.owner.enqueue({'action': 'write_config', 'request_id': 'late', 'params': params})
            self.owner.tick()
        result = self.owner.get_job('late')
        self.assertEqual(result['status'], 'failed')
        self.assertIn('connection stopped', result['error'])
        self.assertTrue(result['receipt_recorded'])
        self.assertIn('backup_id', result['failure'])
        self.assertEqual(path.read_bytes(), b'old')
        self.assertEqual(list(path.parent.glob('.bridge-*')), [])

    def test_native_entry_points_recheck_approval_after_validation(self):
        self.start()
        ops = self.real_ops()
        root = Path(ops.o.modsPath()) / 'A'
        path = root / 'selected.txt'
        hidden = root / 'other.txt.mohidden'
        for file in (path, hidden):
            file.write_bytes(b'original')
        ops.profile_selector = Mock()
        self.disable()
        self.enable()
        with patch.object(ops, '_validate_profile_selection'), patch.object(ops.o.ml, 'removeMod') as remove:
            with self.assertRaisesRegex(RuntimeError, 'connection stopped'):
                ops.select_profile({'profile': 'Other'}, None)
            ops.profile_selector.assert_not_called()
            sep = Mock()
            sep.isSeparator.return_value = True
            sep.absolutePath.return_value = self.owner.data / 'empty'
            sep.absolutePath.return_value.mkdir()
            with patch.object(ops, 'mod', return_value=sep), self.assertRaisesRegex(RuntimeError, 'connection stopped'):
                ops.remove_empty_separator({'mod': 'Empty'}, None)
            remove.assert_not_called()
        for action, target in ((ops.hide_file, path.name), (ops.unhide_file, 'other.txt')):
            with self.subTest(target=target), self.assertRaisesRegex(RuntimeError, 'connection stopped'):
                action({'mod': 'A', 'path': target}, None)
        self.assertEqual(path.read_bytes(), hidden.read_bytes())
        self.assertEqual(path.read_bytes(), b'original')

    def test_disable_during_lock_validation_does_not_enter_native_setter(self):
        self.start()
        ops = self.real_ops()
        snapshot = ops.snapshot()
        profile = Path(snapshot['profile_path'])
        saved = {profile / name: (profile / name).read_bytes()
                 for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt')}
        params = dict(plugin='Child.esp', active=False, expected_profile=snapshot['profile'],
                      expected_revision=snapshot['revision'])
        check = ops._check_toggle_locks
        def intervene(*args):
            locks = check(*args)
            if probe.call_count == 2:
                self.disable()
                self.enable()
            return locks
        with patch.object(ops, '_check_toggle_locks', side_effect=intervene) as probe, \
                patch.object(ops.o.pl, 'setState') as setter:
            with self.assertRaisesRegex(RuntimeError, 'connection stopped'):
                ops.dispatch('set_plugin_active', params)
        setter.assert_not_called()
        current = ops.snapshot()
        self.assertIn('restart MO2', current['running_applications'][0])
        self.assertNotEqual(current['revision'], snapshot['revision'])
        self.assertEqual(snapshot_revision(dict(current, running_applications=[])), snapshot['revision'])
        self.assertEqual(saved, {file: file.read_bytes() for file in saved})

    def test_full_queue_is_revoked_without_synchronous_ledger_churn(self):
        self.start()
        ids = [f'work-{n}' for n in range(self.owner.pending.maxsize)]
        for name in ids:
            self.owner.enqueue({'action': 'write_config', 'request_id': name})
        with patch.object(self.owner.jobs, 'complete', wraps=self.owner.jobs.complete) as complete:
            self.disable()
            self.enable()
            complete.assert_not_called()
            for name in ids:
                self.owner.tick()
                job = self.owner.get_job(name)
                self.assertEqual(job['status'], 'failed')
                self.assertIs(job['failure']['changes_may_have_occurred'], False)
                self.assertTrue(job['receipt_recorded'])
        self.assertTrue(self.owner.pending.empty())
        self.assertEqual(complete.call_count, len(ids))
        self.owner.ops.dispatch.assert_not_called()

    def test_failure_after_an_actual_effect_is_not_relabelled_as_unsent(self):
        self.start()
        effects = []
        def dispatch(action, params):
            effects.append(action)
            self.disable()
            self.enable()
            self.owner.before_native_write()
            effects.append('second')
        self.owner.ops.dispatch.side_effect = dispatch
        request = {'action': 'write_config', 'request_id': 'partial'}
        self.owner.enqueue(request)
        self.owner.tick()
        result = self.owner.get_job('partial')
        self.assertTrue(result['failure']['changes_may_have_occurred'])
        self.assertEqual(result['failure']['phase'], 'operation')
        self.assertTrue(result['receipt_recorded'])
        self.assertEqual(self.owner.enqueue(request)['status'], 'failed')
        self.assertEqual(effects, ['write_config'])

    def test_quit_before_next_tick_preserves_definite_refusal_only_for_queued_writes(self):
        self.start()
        self.owner.enqueue({'action': 'write_config', 'request_id': 'active'})
        self.owner.enqueue({'action': 'status', 'request_id': 'read'})
        self.owner.enqueue({'action': 'write_config', 'request_id': 'queued'})
        def finish(action, params):
            self.disable()
            self.owner.stop()
            self.assertTrue(job_store.JobStore(self.owner.data).get('active')['recovery_required'])
            return {'active': True}
        self.owner.ops.dispatch.side_effect = finish
        self.owner.tick()
        after = job_store.JobStore(self.owner.data)
        refused = after.get('queued')
        self.assertEqual(refused['status'], 'failed')
        self.assertIs(refused['failure']['changes_may_have_occurred'], False)
        self.assertEqual(after.get('active')['status'], 'done')
        self.assertIsNone(after.get('read'))
        self.assertFalse(self.fx.session.exists())
        self.owner.ops.dispatch.assert_called_once_with('write_config', {})
