"""Exercise the plugin's lifetime ownership with separate disposable processes."""

import ast
from contextlib import ExitStack
from hashlib import sha256
import json
import os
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
import uuid


ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__':
    sys.path.insert(0, str(ROOT))

from mo2_codex_bridge.audit_log import append_audit
from mo2_codex_bridge.common import VERSION, RemovedActionError, removed_action_message, write_json
from mo2_codex_bridge.job_store import JobStore, SubmissionQueueFull, WritePermissionDenied, public_job
from mo2_codex_bridge import session_file


def emit(value):
    print(json.dumps(value), flush=True)


def worker(root):
    source = ast.parse((ROOT / 'mo2_codex_bridge/plugin.py').read_text(encoding='utf-8'))
    plugin = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == 'BridgePlugin')
    methods = {'__init__', 'name', 'isActive', 'init', 'start', 'start_connection', 'record_connection_error',
               'retire_session', 'update_connection_label', 'stop', 'enqueue', 'get_job', 'tick', 'fail_job',
               'audit_job', 'plugin_disabled', 'invalidate_connection'}
    fixture = ast.ClassDef(name='FixturePlugin', bases=[], keywords=[], decorator_list=[],
                           body=[node for node in plugin.body if isinstance(node, ast.FunctionDef)
                                 and node.name in methods])
    ui_callbacks = []
    launch_callbacks = []
    resources = []

    def operations(_organizer, _mobase, data, *args, **kwargs):
        def dispatch(action, params):
            assert action == 'write_config'
            with (data / 'fixture-effects.txt').open('a', encoding='utf-8') as stream:
                stream.write(params['text'] + '\n')
            return {'fixture_value': params['text']}

        return SimpleNamespace(dispatch=dispatch, archive_verifier=SimpleNamespace(close=Mock()),
                               conflict_scans=SimpleNamespace(close=Mock()))

    def transport(*args):
        resources.append('listener')
        return SimpleNamespace(server_port=1234, close=Mock())

    observer = SimpleNamespace(aboutToQuit=Mock())
    namespace = {
        '__file__': str(root / 'plugins/mo2_codex_bridge/plugin.py'),
        'Path': Path, 'VERSION': VERSION, 'write_json': write_json, 'ExitStack': ExitStack,
        'queue': queue, 'time': time, 'uuid': uuid, 'json': json, 'secrets': secrets, 'append_audit': append_audit,
        'JobStore': JobStore, 'SubmissionQueueFull': SubmissionQueueFull, 'WritePermissionDenied': WritePermissionDenied,
        'public_job': public_job, 'WRITE_ACTIONS': {'write_config'}, 'Operations': operations, 'mobase': object(),
        'RemovedActionError': RemovedActionError, 'removed_action_message': removed_action_message,
        'RunningApplications': lambda **kwargs: SimpleNamespace(),
        'QApplication': SimpleNamespace(instance=lambda: observer, activeModalWidget=lambda: None),
        'QTimer': Mock(side_effect=lambda *args: Mock(isActive=lambda: True)), 'LocalTransport': transport,
        'NexusDownloads': lambda *args, **kwargs: SimpleNamespace(close=Mock()),
        'publish_session': session_file.publish_session, 'remove_owned_session': session_file.remove_owned_session,
        # A frozen baseline does not provide the new function or call it.
        'acquire_bridge_owner': getattr(session_file, 'acquire_bridge_owner', None),
    }
    exec(compile(ast.fix_missing_locations(ast.Module(body=[fixture], type_ignores=[])),
                 '<disposable bridge lifecycle>', 'exec'), namespace)
    owner = namespace['FixturePlugin']()
    owner.connection_label = Mock()
    for callback in ('refresh_sync', 'select_profile', 'wait_until', 'deliver_pending_quit', 'before_native_write',
                     'archive_installer', 'audit_skse_event', 'before_run', 'finished_run', 'service_active_work',
                     'retry_start', 'wait_for_native_idle'):
        setattr(owner, callback, Mock())
    organizer = SimpleNamespace(pluginSetting=lambda *args: True, isPluginEnabled=lambda name: True,
                                onPluginDisabled=Mock(), onPluginEnabled=Mock(), onAboutToRun=launch_callbacks.append,
                                onFinishedRun=launch_callbacks.append, onUserInterfaceInitialized=ui_callbacks.append)
    assert owner.init(organizer)
    for callback in ui_callbacks:
        callback(object())
    owner.update_connection_label()
    emit({'owner': owner.server is not None, 'launch_callbacks': len(launch_callbacks),
          'listeners': len(resources), 'caption': owner.connection_label.setText.call_args.args[0]})

    def request(job, text):
        return owner.enqueue({'action': 'write_config', 'params': {'text': text}, 'request_id': job})

    for command in sys.stdin:
        if command.strip() == 'exit':
            break
        if command.strip() == 'crash':
            os._exit(0)
        if command.strip() == 'seed':
            complete = request('fixture-completed', 'original result')
            owner.tick()
            assert owner.get_job(complete['job_id'])['receipt_recorded']
            written = owner.jobs._read(complete['job_id'])['outcome']
            unfinished = request('fixture-unfinished', 'must never execute after restart')
            emit({'completed': written, 'unfinished': unfinished})
        elif command.strip() == 'replay':
            terminal = request('fixture-completed', 'original result')
            interrupted = request('fixture-unfinished', 'must never execute after restart')
            try:
                request('fixture-completed', 'changed parameters')
            except ValueError as error:
                mismatch = str(error)
            else:
                raise AssertionError('Another operation reused an existing ID')
            emit({'terminal': terminal, 'interrupted': interrupted, 'mismatch': mismatch,
                  'receipt': owner.get_job(terminal['job_id']), 'no_pending': owner.pending.empty()})
        elif command.strip() == 'stop':
            owner.stop()
            emit({'session_retired': not (owner.data / 'session.json').exists()})
        elif command.strip() == 'new':
            receipt = request('fixture-followup', 'new result')
            owner.tick()
            emit(owner.get_job(receipt['job_id']))
    if owner.server is not None:
        owner.stop()


class FixtureProcess:
    def __init__(self, path):
        self.proc = subprocess.Popen(
            [sys.executable, '-B', str(Path(__file__).resolve()), '--worker', str(path)],
            executable=sys.executable, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding='utf-8'
        )

    def receive(self):
        replies = queue.Queue(maxsize=1)
        reader = Thread(target=lambda: replies.put(self.proc.stdout.readline()), daemon=True)
        reader.start()
        line = replies.get(timeout=12)
        if not line:
            raise RuntimeError(self.proc.stderr.read())
        return json.loads(line)

    def send(self, command):
        self.proc.stdin.write(command + '\n')
        self.proc.stdin.flush()
        return self.receive()

    def finish(self, command='exit'):
        result, error = self.proc.communicate(command + '\n', timeout=12)
        if self.proc.returncode:
            raise RuntimeError(error)
        return result

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.communicate(timeout=12)
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            stream.close()


def evidence(data):
    """Hash the shared state without opening the process-locked files."""
    excluded = {'session.lock', 'owner.lock'}
    return {path.relative_to(data).as_posix(): sha256(path.read_bytes()).hexdigest()
            for path in data.rglob('*') if path.is_file() and path.name not in excluded}


class BridgeOwnerTests(unittest.TestCase):
    def setUp(self):
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)

    def actor(self, path):
        process = FixtureProcess(path)
        self.addCleanup(process.close)
        return process, process.receive()

    def test_denied_contender_leaves_exact_owner_evidence_and_clean_exit_hands_off(self):
        root = self.root
        shared = root / 'shared'
        data = shared / 'plugins/data/mo2_codex_bridge'
        first, startup = self.actor(shared)
        self.assertTrue(startup['owner'])
        self.assertTrue((data / 'session.json').is_file())
        completed = first.send('seed')['completed']
        (data / 'startup-error.json').write_bytes(b'owner startup evidence')
        original = evidence(data)

        # Use a different spelling of the same directory in another process.
        second, refusal = self.actor(shared / '..' / 'shared')
        self.assertFalse(refusal['owner'])
        self.assertEqual(refusal['listeners'], 0)
        self.assertEqual(refusal['launch_callbacks'], 0)
        self.assertIn('Another MO2 process owns this bridge data directory', refusal['caption'])
        second.finish()
        self.assertEqual(evidence(data), original)

        separate, other_startup = self.actor(root / 'independent')
        self.assertTrue(other_startup['owner'])
        self.assertEqual(separate.send('new')['result'], {'fixture_value': 'new result'})
        separate.finish()
        self.assertEqual(evidence(data), original)

        self.assertTrue(first.send('stop')['session_retired'])
        self.assertEqual(evidence(data), {key: value for key, value in original.items() if key != 'session.json'})
        during_exit, refusal = self.actor(shared)
        self.assertFalse(refusal['owner'])
        during_exit.finish()
        first.finish()
        self.assertTrue((data / 'owner.lock').is_file())

        successor, startup = self.actor(shared)
        self.assertTrue(startup['owner'])
        found = successor.send('replay')
        self.assertEqual(found['receipt'], completed)
        self.assertEqual(found['terminal'], {'job_id': 'fixture-completed', 'status': 'done'})
        self.assertEqual(found['interrupted']['job_id'], 'fixture-unfinished')
        self.assertTrue(found['interrupted']['recovery_required'])
        self.assertTrue(found['no_pending'])
        self.assertIn('belongs to another operation', found['mismatch'])
        self.assertEqual({key: value for key, value in evidence(data).items() if key != 'session.json'},
                         {key: value for key, value in original.items() if key != 'session.json'})
        self.assertEqual((data / 'fixture-effects.txt').read_text(encoding='utf-8'), 'original result\n')
        self.assertEqual(successor.send('new')['result'], {'fixture_value': 'new result'})
        successor.finish()
        self.assertEqual((data / 'fixture-effects.txt').read_text(encoding='utf-8'),
                         'original result\nnew result\n')

    def test_terminated_owner_does_not_hold_the_lock_or_requeue_a_durable_claim(self):
        shared = self.root / 'shared'
        data = shared / 'plugins/data/mo2_codex_bridge'
        owner, startup = self.actor(shared)
        self.assertTrue(startup['owner'])
        previous = owner.send('seed')['completed']
        old_session = (data / 'session.json').read_bytes()

        contender, refused = self.actor(shared)
        self.assertFalse(refused['owner'])
        contender.finish()
        owner.finish('crash')
        self.assertEqual((data / 'session.json').read_bytes(), old_session)

        successor, startup = self.actor(shared)
        self.assertTrue(startup['owner'])
        self.assertNotEqual((data / 'session.json').read_bytes(), old_session)
        found = successor.send('replay')
        self.assertEqual(found['receipt'], previous)
        self.assertTrue(found['interrupted']['recovery_required'])
        self.assertTrue(found['no_pending'])
        self.assertEqual((data / 'fixture-effects.txt').read_text(encoding='utf-8'), 'original result\n')
        successor.finish()
        self.assertFalse((data / 'session.json').exists())

    def test_unsafe_owner_lock_refuses_before_native_resources_or_shared_diagnostics(self):
        root = self.root
        data = root / 'plugins/data/mo2_codex_bridge'
        unsafe = data / 'owner.lock'
        unsafe.mkdir(parents=True)
        publication = data / 'session.json'
        publication.write_bytes(b'untouched publication')
        diagnostic = data / 'startup-error.json'
        diagnostic.write_bytes(b'untouched startup evidence')
        contender, refused = self.actor(root)
        self.assertFalse(refused['owner'])
        self.assertEqual(refused['launch_callbacks'], 0)
        self.assertEqual(refused['listeners'], 0)
        contender.finish()
        self.assertEqual(publication.read_bytes(), b'untouched publication')
        self.assertEqual(diagnostic.read_bytes(), b'untouched startup evidence')


if __name__ == '__main__':
    if len(sys.argv) == 3 and sys.argv[1] == '--worker':
        worker(Path(sys.argv[2]))
    else:
        unittest.main()
