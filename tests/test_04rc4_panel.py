"""Exercise the plugin and its GUI callbacks without starting Qt, MO2 or a listener."""
import importlib.util
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from mo2_codex_bridge import job_store
from client import BridgeOperationError, BridgePendingError
import test_client_recovery


def load_plugin(root):
    source = Path(job_store.__file__).with_name('plugin.py')
    spec = importlib.util.spec_from_file_location('mo2_codex_bridge.fixture_panel', source)
    plugin = importlib.util.module_from_spec(spec)
    widgets = SimpleNamespace(QApplication=Mock(activeModalWidget=Mock(return_value=None)),
                              QCheckBox=Mock(), QComboBox=Mock(), QDialog=Mock(),
                              QLabel=lambda *args: Mock(), QPushButton=Mock(), QVBoxLayout=Mock())
    stubs = {
        'mobase': SimpleNamespace(IPluginTool=object),
        'PyQt6': SimpleNamespace(),
        'PyQt6.QtCore': SimpleNamespace(QEvent=object, QEventLoop=object, QTimer=Mock(side_effect=lambda *_: Mock())),
        'PyQt6.QtGui': SimpleNamespace(QIcon=object),
        'PyQt6.QtWidgets': widgets,
        'mo2_codex_bridge.transport': SimpleNamespace(LocalTransport=Mock()),
    }
    with patch.dict(sys.modules, stubs), patch.object(sys.modules['mo2_codex_bridge'], 'dialogs', Mock(), create=True):
        spec.loader.exec_module(plugin)
    plugin.__file__ = str(root / 'plugins/mo2_codex_bridge/plugin.py')
    plugin.acquire_bridge_owner = Mock()
    plugin.Operations = Mock(return_value=SimpleNamespace(
        dispatch=Mock(return_value={'saved': True}), nexus=None, archive_verifier=Mock(),
        disk_work=SimpleNamespace(recheck_active=False)))
    plugin.RunningApplications = Mock(return_value=Mock(global_uncertainty=None))
    plugin.NexusDownloads = Mock()
    plugin.LocalTransport.return_value.server_port = 12345
    plugin.LocalTransport.return_value.server.isListening.return_value = True
    return plugin


class PanelTests(unittest.TestCase):
    _transport_connections = test_client_recovery.PluginRecoveryTests._transport_connections

    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.plugin = load_plugin(Path(temporary.name))
        self.owner = self.plugin.BridgePlugin()
        self.owner._parentWidget = Mock()
        self.settings = {'enabled': True, 'allow_changes': True, 'allow_permanent_removal': False}
        self.organizer = Mock()
        self.organizer.pluginSetting.side_effect = lambda name, key: None if key == 'enabled' else self.settings.get(key)
        self.organizer.isPluginEnabled.side_effect = lambda name: self.settings.get('enabled', True)
        self.window = Mock()
        self.show_message = self.window.statusBar.return_value.showMessage
        self.assertTrue(self.owner.init(self.organizer))
        self.addCleanup(self.owner.stop)
        self.start = self.organizer.onUserInterfaceInitialized.call_args.args[0]
        self.run = self.organizer.onAboutToRun.call_args.args[0]
        self.session = self.owner.data / 'session.json'

    def caption(self):
        self.owner.display()
        self.organizer.setPluginSetting.assert_not_called()
        return self.owner.connection_label.setText.call_args.args[0]

    def test_disabled_start_requires_restart_even_after_reenable(self):
        self.settings['enabled'] = False
        self.start(self.window)
        self.assertIn('disabled', self.caption())
        self.settings['enabled'] = True
        self.assertIn('restart MO2', self.caption())
        self.start(self.window)
        self.plugin.LocalTransport.assert_not_called()
        self.plugin.NexusDownloads.assert_not_called()
        self.plugin.QTimer.assert_not_called()
        self.assertFalse(self.session.exists())

    def test_disable_and_reenable_existing_listener_without_republication(self):
        self.start(self.window)
        before = self.session.read_bytes()
        self.assertEqual(self.caption(), 'Connection ready')
        self.settings['enabled'] = False
        self.assertIn('disabled', self.caption())
        self.assertIn('restart MO2', self.caption())
        self.settings['enabled'] = True
        self.assertIn('Connected for reads', self.caption())
        self.assertIn('restart MO2', self.caption())
        self.assertEqual(self.session.read_bytes(), before)
        self.plugin.LocalTransport.assert_called_once()
        self.assertEqual(self.plugin.QTimer.call_count, 2)

    def test_open_panel_follows_enabled_changes_without_restarting_or_polling(self):
        self.start(self.window)
        self.assertEqual(self.caption(), 'Connection ready')
        self.caption()
        for hook in (self.organizer.onPluginDisabled, self.organizer.onPluginEnabled):
            hook.assert_called_once()
            self.assertEqual(hook.call_args.args[0], self.owner.name())
        self.organizer.pluginSetting.reset_mock()
        self.organizer.isPluginEnabled.reset_mock()
        for _ in range(10):
            self.owner.tick()
            self.owner.service_active_work()
        self.organizer.pluginSetting.assert_not_called()
        self.organizer.isPluginEnabled.assert_not_called()
        for enabled, expected in ((False, 'disabled'), (True, 'Connected for reads')):
            self.settings['enabled'] = enabled
            hook = self.organizer.onPluginEnabled if enabled else self.organizer.onPluginDisabled
            hook.call_args.args[1]()
            self.assertIn(expected, self.owner.connection_label.setText.call_args.args[0])
        self.organizer.setPluginSetting.assert_not_called()
        self.plugin.LocalTransport.assert_called_once()
        self.assertEqual(self.plugin.QTimer.call_count, 2)

    def test_missing_optional_callback_refreshes_on_reopen_and_malformed_settings_fail_closed(self):
        self.organizer.onPluginEnabled.side_effect = TypeError('unsupported hook')
        self.owner = self.plugin.BridgePlugin()
        self.owner._parentWidget = Mock()
        self.assertTrue(self.owner.init(self.organizer))
        self.addCleanup(self.owner.stop)
        del self.settings['enabled']
        self.owner.start(self.window)
        self.assertEqual(self.caption(), 'Connection ready')
        for value in (None, 0, 1, 'false', 'true', [], {}):
            with self.subTest(value=value):
                self.settings['enabled'] = value
                self.assertIn('unavailable', self.caption())
                with self.assertRaises(job_store.WritePermissionDenied):
                    self.owner.enqueue({'action': 'installer_choose'})
        self.plugin.dialogs.choose.assert_not_called()
        self.assertFalse(self.owner.jobs.root.exists())

    def test_unreadable_setting_blocks_new_admission_and_installer_automation(self):
        self.start(self.window)
        self.organizer.isPluginEnabled.side_effect = RuntimeError('PRIVATE')
        self.assertIn('unavailable', self.caption())
        self.assertNotIn('PRIVATE', self.caption())
        with self.assertRaises(job_store.WritePermissionDenied) as refused:
            self.owner.enqueue({'action': 'write_config'})
        self.assertNotIn('PRIVATE', str(refused.exception))
        self.assertFalse(self.owner.jobs.root.exists())
        self.owner.busy = self.owner.archive_native_active = True
        self.owner.service_active_work()
        self.plugin.dialogs.accept_quick_install.assert_not_called()

    def test_disable_during_startup_retry_never_creates_a_second_listener(self):
        self.plugin.LocalTransport.side_effect = OSError('fixture startup failure')
        self.start(self.window)
        self.assertIn('Retrying once', self.caption())
        self.settings['enabled'] = False
        self.plugin.QTimer.singleShot.call_args.args[1]()
        self.assertIn('disabled', self.caption())
        self.settings['enabled'] = True
        self.assertIn('restart MO2', self.caption())
        self.plugin.LocalTransport.assert_called_once()
        self.assertFalse(self.session.exists())

    def test_panel_reports_lost_listener_or_timer_and_handles_deleted_widgets(self):
        self.start(self.window)
        for probe in (self.owner.server.server.isListening, self.owner.timer.isActive,
                      self.owner.observation_timer.isActive):
            probe.return_value = False
            self.assertIn('restart MO2', self.caption())
            probe.return_value = True
            self.assertEqual(self.caption(), 'Connection ready')
        self.owner.server.server.isListening.side_effect = RuntimeError('deleted widget')
        self.assertIn('restart MO2', self.caption())
        self.owner.connection_label.setText.side_effect = RuntimeError('deleted widget')
        self.owner.stop()
        self.assertFalse(self.session.exists())
        self.plugin.LocalTransport.return_value.close.assert_called_once_with()

    def test_shutdown_updates_open_panel_and_late_start_never_reopens_listener(self):
        self.start(self.window)
        self.assertEqual(self.caption(), 'Connection ready')
        self.owner.stop()
        self.assertIn('stopped', self.owner.connection_label.setText.call_args.args[0])
        self.start(self.window)
        self.assertFalse(self.session.exists())
        self.plugin.LocalTransport.assert_called_once()

    def test_stale_client_cannot_admit_new_jobs_but_can_check_and_replay_an_exact_id(self):
        self.start(self.window)
        client, sockets = self._transport_connections()
        with sockets:
            client.submit('write_config', request_id='before-disable')
            self.owner.tick()
            receipt = client.job('before-disable')
            self.assertEqual(receipt['status'], 'done')
            before = {path.name: path.read_bytes() for path in self.owner.jobs.root.rglob('*.json')}
            self.settings['enabled'] = False
            for action in ('status', 'write_config', 'installer_state', 'installer_choose'):
                with self.subTest(action=action):
                    with self.assertRaises(BridgeOperationError) as denied:
                        client.submit(action)
                    self.assertIn('disabled', str(denied.exception))
                    self.assertFalse(denied.exception.failure['attempt_submitted'])
            with self.assertRaises(BridgePendingError) as uncertain:
                client.submit('write_config', request_id='other-id')
            self.assertFalse(uncertain.exception.failure['attempt_submitted'])
            self.assertEqual(uncertain.exception.failure['outcome'], 'unknown')
            self.assertIsNone(self.owner.get_job('other-id'))
            self.assertEqual(client.submit('write_config', request_id='before-disable')['status'], 'done')
            self.assertEqual(client.job('before-disable'), receipt)
            self.assertTrue(self.owner.pending.empty())
            self.assertEqual(before, {path.name: path.read_bytes() for path in self.owner.jobs.root.rglob('*.json')})
            self.owner.ops.dispatch.assert_called_once_with('write_config', {})
            self.plugin.dialogs.state.assert_not_called()
            self.plugin.dialogs.choose.assert_not_called()
            self.settings['enabled'] = True
            self.assertEqual(client.submit('status')['status'], 'queued')

    def test_disabled_after_queue_fails_at_execution_and_cannot_automate_installer(self):
        self.start(self.window)
        self.owner.enqueue({'action': 'write_config', 'request_id': 'already-queued'})
        self.settings['enabled'] = False
        self.owner.tick()
        receipt = self.owner.get_job('already-queued')
        self.assertEqual(receipt['status'], 'failed')
        self.assertFalse(receipt['failure']['changes_may_have_occurred'])
        self.owner.ops.dispatch.assert_not_called()
        self.owner.busy = self.owner.archive_native_active = True
        self.owner.service_active_work()
        self.owner.ops.running.poll.assert_called_once_with()
        self.plugin.dialogs.accept_quick_install.assert_not_called()
        self.settings['enabled'] = True
        self.owner.service_active_work()
        self.plugin.dialogs.accept_quick_install.assert_not_called()

    def test_shutdown_refuses_new_work_without_claiming_id(self):
        self.start(self.window)
        self.owner.stop()
        with self.assertRaises(job_store.WritePermissionDenied):
            self.owner.enqueue({'action': 'write_config', 'request_id': 'late-id'})
        self.assertIsNone(self.owner.get_job('late-id'))
        self.assertFalse(self.owner.jobs.root.exists())

    def test_veto_explains_read_and_write_without_echoing_arguments_or_creating_launch(self):
        self.start(self.window)
        for action in ('write_config', 'snapshot', '<html>' + 'PRIVATE' * 1000):
            self.owner.ops.dispatch.side_effect = lambda *_: {'allowed': self.run('PRIVATE.exe', 'PRIVATE arguments')}
            receipt = self.owner.enqueue({'action': action, 'params': {'value': 'PRIVATE'}})
            self.owner.tick()
            self.assertFalse(self.owner.get_job(receipt['job_id'])['result']['allowed'])
            self.show_message.assert_called_once()
            message, duration = self.show_message.call_args.args
            self.assertIn('Run', message)
            self.assertIn('Codex', message)
            self.assertIn('try again', message)
            self.assertNotIn('PRIVATE', message)
            self.assertLessEqual(len(message), 160)
            self.assertTrue(1000 <= duration <= 15000)
            if 'PRIVATE' not in action:
                self.assertIn(action.replace('_', ' '), message)
            self.show_message.reset_mock()
        self.owner.ops.running.starting.assert_not_called()
        self.owner.ops.nexus.cancel_archive_reads.assert_not_called()

    def test_installer_and_stopping_veto_explain_distinct_next_steps(self):
        self.start(self.window)
        self.owner.busy = self.owner.archive_native_active = True
        self.assertFalse(self.run('fixture'))
        self.show_message.assert_called_once()
        self.assertIn('installer', self.show_message.call_args.args[0])
        self.owner.active_staged_inspection = Event()
        self.owner.stopping = True
        try:
            self.assertFalse(self.run('fixture'))
            self.assertIn('closing', self.show_message.call_args.args[0])
            self.assertFalse(self.owner.active_staged_inspection.is_set())
            self.owner.ops.running.starting.assert_not_called()
        finally:
            self.owner.stopping = False

    def test_unavailable_status_bar_never_undoes_veto(self):
        self.start(self.window)
        self.owner.busy = True
        self.window.statusBar.side_effect = RuntimeError('deleted window')
        self.assertFalse(self.run('fixture'))
        self.owner.ops.running.starting.assert_not_called()
        self.caption()
        self.assertIsNotNone(getattr(self.owner, 'run_veto_label', None))
        self.assertIn('Last blocked launch', self.owner.run_veto_label.setText.call_args.args[0])
        self.owner.run_veto_label.setVisible.assert_called_with(True)

    def test_destroyed_panel_does_not_hide_status_bar_notice(self):
        self.start(self.window)
        self.owner.busy = True
        self.caption()
        self.assertIsNotNone(getattr(self.owner, 'run_veto_label', None))
        self.owner.run_veto_label.setText.side_effect = RuntimeError('deleted widget')
        self.assertFalse(self.run('fixture'))
        self.show_message.assert_called_once()
        self.owner.ops.running.starting.assert_not_called()

    def test_idle_and_yielding_reads_keep_launch_and_interruption_callbacks(self):
        self.start(self.window)
        self.assertTrue(self.run('fixture'))
        self.owner.busy = True
        event = self.owner.active_staged_inspection = Event()
        self.assertTrue(self.run('fixture'))
        self.assertTrue(event.is_set())
        self.owner.active_staged_inspection = None
        self.owner.ops.disk_work.recheck_active = True
        for action in ('nexus_find_archive', 'nexus_download_status'):
            self.owner.active_job = {'action': action}
            self.assertTrue(self.run('fixture'))
        self.assertEqual(self.owner.ops.running.starting.call_count, 4)
        self.assertEqual(self.owner.ops.nexus.cancel_archive_reads.call_count, 4)
        self.show_message.assert_not_called()
