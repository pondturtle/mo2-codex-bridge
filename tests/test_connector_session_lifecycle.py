"""Startup and ownership fixtures using real local files and simulated Qt resources."""

import ast
from contextlib import ExitStack
import json
from pathlib import Path
import queue
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from mo2_codex_bridge.common import VERSION, write_json
from mo2_codex_bridge.session_file import publish_session, remove_owned_session


ROOT = Path(__file__).resolve().parents[1]


class FixtureTimer:
    def __init__(self):
        self.timeout = Mock()
        self.start = Mock()
        self.stop = Mock()
        self.deleteLater = Mock()
        self.isActive = Mock(return_value=True)


class ConnectorLifecycleTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.data = Path(temporary.name)
        self.session = self.data / 'session.json'
        self.started = []
        self.scheduled = []
        self.quit_signal = Mock()
        self.window = object()

        def allocations(constructor, name):
            def create(*args, **kwargs):
                resource = constructor()
                self.started.append((name, resource))
                return resource
            return create

        source = (ROOT / 'mo2_codex_bridge/plugin.py').read_text(encoding='utf-8')
        plugin = next(node for node in ast.parse(source).body
                      if isinstance(node, ast.ClassDef) and node.name == 'BridgePlugin')
        selected = {'__init__', 'update_connection_label', 'start', 'retry_start', 'start_connection',
                    'record_connection_error', 'retire_session', 'service_active_work', 'connection_allows_write', 'stop'}
        methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in selected]
        fixture = ast.ClassDef(name='FixturePlugin', bases=[], keywords=[], body=methods, decorator_list=[])
        timer = Mock(side_effect=allocations(FixtureTimer, 'timer'))
        timer.singleShot.side_effect = lambda delay, callback: self.scheduled.append((delay, callback))
        self.namespace = {
            '__file__': str(ROOT / 'mo2_codex_bridge/plugin.py'), 'queue': queue, 'time': time,
            'Path': Path, 'secrets': secrets, 'VERSION': VERSION, 'ExitStack': ExitStack,
            'QApplication': SimpleNamespace(instance=lambda: SimpleNamespace(aboutToQuit=self.quit_signal)),
            'QTimer': timer, 'write_json': write_json, 'remove_owned_session': remove_owned_session,
            'dialogs': SimpleNamespace(accept_quick_install=Mock()),
            'publish_session': Mock(side_effect=publish_session),
            'NexusDownloads': Mock(side_effect=allocations(lambda: SimpleNamespace(close=Mock()), 'nexus')),
            'LocalTransport': Mock(side_effect=allocations(
                lambda: SimpleNamespace(server_port=1234, close=Mock()), 'transport')),
        }
        module = ast.fix_missing_locations(ast.Module(body=[fixture], type_ignores=[]))
        exec(compile(module, '<connector lifecycle fixture>', 'exec'), self.namespace)

    def plugin(self):
        owner = self.namespace['FixturePlugin']()
        owner.data = self.data
        owner.organizer = object()
        owner.wait_until = lambda *args: False
        owner.tick = Mock()
        owner.isActive = Mock(return_value=True)
        owner.ops = SimpleNamespace(nexus=None, running=SimpleNamespace(poll=Mock()),
                                    archive_verifier=SimpleNamespace(close=Mock()),
                                    conflict_scans=SimpleNamespace(close=Mock()))
        owner.connection_label = Mock()
        return owner

    def assert_released(self, resources):
        for name, value in resources:
            if name == 'timer':
                value.stop.assert_called_once_with()
                value.deleteLater.assert_called_once_with()
            else:
                value.close.assert_called_once_with()

    def test_failed_publication_retires_partial_resources_and_retries_once(self):
        owner = self.plugin()
        publish_session(self.data, {'token': 'old fixture owner'})
        needs_retry = True

        def publish(data, record):
            nonlocal needs_retry
            for name, timer in self.started[-2:]:
                self.assertEqual(name, 'timer')
                timer.start.assert_called_once_with(100)
                timer.isActive.assert_called_once_with()
            if needs_retry:
                needs_retry = False
                raise OSError('fixture publication failure')
            publish_session(data, record)

        self.namespace['publish_session'].side_effect = publish
        owner.start(self.window)
        self.assertIsNone(owner.server)
        self.assertIsNone(owner.timer)
        self.assertIsNone(owner.observation_timer)
        self.assertIsNone(owner.ops.nexus)
        self.assertEqual(owner.token, '')
        self.assertEqual(json.loads(self.session.read_bytes())['token'], 'old fixture owner')
        self.assert_released(self.started)
        self.assertEqual(len(self.scheduled), 1)
        self.assertIn('Retrying once', owner.connection_label.setText.call_args.args[0])

        self.scheduled[0][1]()
        self.quit_signal.connect.assert_called_once_with(owner.stop)
        self.assertEqual(len(self.started), 8)
        self.assertEqual(json.loads(self.session.read_bytes())['token'], owner.token)
        self.assertEqual(owner.connection_label.setText.call_args.args[0], 'Connection ready')
        owner.stop()
        self.assertFalse(self.session.exists())
        self.assert_released(self.started)
        owner.ops.conflict_scans.close.assert_called_once_with()

    def test_timer_failure_leaves_no_session_and_no_unbounded_retry(self):
        def bad_timer(parent):
            resource = FixtureTimer()
            self.started.append(('timer', resource))
            resource.start.side_effect = RuntimeError('fixture timer failure')
            return resource

        self.namespace['QTimer'].side_effect = bad_timer
        owner = self.plugin()
        owner.start(self.window)
        self.scheduled[0][1]()
        self.assertEqual(len(self.scheduled), 1)
        self.assertEqual(len(self.started), 6)
        self.assert_released(self.started)
        self.namespace['publish_session'].assert_not_called()
        self.assertFalse(self.session.exists())
        self.assertIn('startup-error.json', owner.connection_label.setText.call_args.args[0])
        self.assertIn('fixture timer failure', (self.data / 'startup-error.json').read_text(encoding='utf-8'))
        owner.stop()
        owner.stop()
        owner.ops.archive_verifier.close.assert_called_once_with()

    def test_inactive_observation_timer_releases_dispatch_timer_before_retry(self):
        create = self.namespace['QTimer'].side_effect

        def inactive_then_active(parent):
            timer = create(parent)
            if len(self.started) == 4:
                timer.isActive.return_value = False
            return timer

        self.namespace['QTimer'].side_effect = inactive_then_active
        owner = self.plugin()
        owner.start(self.window)
        self.assert_released(self.started)
        self.assertIsNone(owner.timer)
        self.assertIsNone(owner.observation_timer)
        self.namespace['publish_session'].assert_not_called()
        self.assertFalse(self.session.exists())
        self.assertIn('Bridge observation timer did not start',
                      (self.data / 'startup-error.json').read_text(encoding='utf-8'))
        self.scheduled[0][1]()
        self.assertIsNot(owner.timer, owner.observation_timer)
        self.namespace['publish_session'].assert_called_once()
        self.assertEqual(len(self.scheduled), 1)
        owner.stop()
        self.assert_released(self.started)

    def test_observation_timer_is_independent_and_only_services_an_active_archive_dialog(self):
        owner = self.plugin()
        owner.start(self.window)
        owner.timer.timeout.connect.assert_called_once_with(owner.tick)
        owner.observation_timer.timeout.connect.assert_called_once_with(owner.service_active_work)
        observation_slot = owner.observation_timer.timeout.connect.call_args.args[0]
        observer = owner.ops.running.poll
        accept = self.namespace['dialogs'].accept_quick_install

        owner.busy = True
        observation_slot()
        observer.assert_called_once_with()
        accept.assert_not_called()

        owner.archive_native_active = True
        observation_slot()
        self.assertEqual(observer.call_count, 2)
        accept.assert_called_once_with(owner)

        owner.stop()
        observation_slot()
        self.assertEqual(observer.call_count, 2)
        accept.assert_called_once_with(owner)
        owner.tick.assert_not_called()
        self.assert_released(self.started)

    def test_shutdown_before_retry_never_creates_new_listener(self):
        self.namespace['publish_session'].side_effect = OSError('fixture shutdown pending')
        owner = self.plugin()
        owner.start(self.window)
        owner.stop()
        self.scheduled[0][1]()
        self.assertEqual(self.namespace['publish_session'].call_count, 1)
        self.assertEqual(len(self.started), 4)
        self.assert_released(self.started)
        self.assertFalse(self.session.exists())

    def test_native_setting_read_failure_reports_and_retries_before_allocating(self):
        owner = self.plugin()
        owner.isActive.side_effect = [OSError('fixture setting lookup failed'), True, True]
        owner.start(self.window)
        self.assertEqual(len(self.scheduled), 1)
        self.assertEqual(self.started, [])
        self.assertIn('fixture setting lookup failed', (self.data / 'startup-error.json').read_text(encoding='utf-8'))
        self.scheduled[0][1]()
        self.assertEqual(len(self.started), 4)
        self.assertEqual(json.loads(self.session.read_bytes())['token'], owner.token)
        self.quit_signal.connect.assert_called_once_with(owner.stop)
        owner.stop()
        self.assert_released(self.started)

    def test_closing_older_owner_preserves_newer_publication(self):
        older, newer = self.plugin(), self.plugin()
        older.start(self.window)
        older_token = older.token
        newer.start(self.window)
        self.assertNotEqual(older_token, newer.token)
        published = self.session.read_bytes()
        older.stop()
        self.assertEqual(self.session.read_bytes(), published)
        self.assertIsNotNone(newer.server)
        newer.stop()
        self.assertFalse(self.session.exists())
        self.assertTrue((self.data / 'session.lock').exists())
        self.assert_released(self.started)

    def test_failed_diagnostic_write_does_not_break_startup_retry(self):
        self.namespace['publish_session'].side_effect = OSError('fixture disk failure')
        self.namespace['write_json'] = Mock(side_effect=OSError('fixture diagnostic failure'))
        owner = self.plugin()
        owner.start(self.window)
        self.scheduled[0][1]()
        self.assertEqual(len(self.started), 8)
        self.assert_released(self.started)
        self.assertIn('startup-error.json', owner.connection_label.setText.call_args.args[0])
        self.assertFalse(self.session.exists())
        owner.stop()

    def test_process_lock_serializes_publication_and_cleanup_and_releases_on_exit(self):
        publish_session(self.data, {'token': 'fixture old owner'})
        previous = self.session.read_bytes()
        child_code = """
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from mo2_codex_bridge.session_file import _session_lock
with _session_lock(Path(sys.argv[2])):
    print('locked', flush=True)
    if sys.stdin.buffer.read(1):
        import os
        os._exit(0)
"""
        child = subprocess.Popen([sys.executable, '-B', '-c', child_code, str(ROOT), str(self.data)],
                                 executable=sys.executable, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE)
        with child:
            ready = queue.Queue(maxsize=1)
            reader = Thread(target=lambda: ready.put(child.stdout.readline()), daemon=True)
            reader.start()
            try:
                self.assertEqual(ready.get(timeout=12).strip(), b'locked')
                with self.assertRaisesRegex(RuntimeError, 'updated by another instance'):
                    publish_session(self.data, {'token': 'fixture new owner'})
                with self.assertRaisesRegex(RuntimeError, 'updated by another instance'):
                    remove_owned_session(self.data, 'fixture old owner')
                self.assertEqual(self.session.read_bytes(), previous)
            finally:
                try:
                    child.communicate(b'x', timeout=12)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.communicate(timeout=12)
                    raise
        self.assertEqual(child.returncode, 0)
        publish_session(self.data, {'token': 'fixture new owner'})
        self.assertFalse(remove_owned_session(self.data, 'fixture old owner'))
        self.assertTrue(remove_owned_session(self.data, 'fixture new owner'))

    def test_rejected_listener_is_closed_and_scheduled_for_qt_deletion(self):
        source = (ROOT / 'mo2_codex_bridge/transport.py').read_text(encoding='utf-8')
        transport = next(node for node in ast.parse(source).body
                         if isinstance(node, ast.ClassDef) and node.name == 'LocalTransport')
        module = ast.fix_missing_locations(ast.Module(body=[transport], type_ignores=[]))
        rejected = Mock()
        rejected.listen.return_value = False
        rejected.errorString.return_value = 'fixture listener failure'
        timer = Mock()
        namespace = {'QTcpServer': lambda parent: rejected, 'QHostAddress': str,
                     'QTimer': lambda parent: timer, '_MAX_CONNECTIONS': 16}
        exec(compile(module, '<transport startup fixture>', 'exec'), namespace)
        with self.assertRaisesRegex(RuntimeError, 'fixture listener failure'):
            namespace['LocalTransport'](object(), self.window)
        rejected.close.assert_called_once_with()
        rejected.deleteLater.assert_called_once_with()
        timer.stop.assert_called_once_with()
