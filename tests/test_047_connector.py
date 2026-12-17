"""MCP projections, definite refusals and the permanent client-only zipapp."""
from copy import deepcopy
from hashlib import sha256
import io
import json
from pathlib import Path
import unittest
from unittest.mock import Mock, patch
from zipfile import ZipFile

import client
import mcp_server as mcp
import test_client_recovery as recovery
import test_stable_connector_setup as fixtures


setup = fixtures.setup
MEMBERS = {'__main__.py', 'client.py', 'LICENSE', 'mo2_codex_bridge/__init__.py',
           'mo2_codex_bridge/common.py', '.bridge-connector.json'}


def call(bridge, tool, **arguments):
    return mcp.dispatch({'method': 'tools/call', 'params': {'name': tool, 'arguments': arguments}}, bridge)


class CompactConflictTests(unittest.TestCase):
    def test_single_row_and_job_keep_the_same_bytes_until_there_is_a_scope_to_share(self):
        bridge = Mock()
        page = {'scope': 'scan', 'mod': 'B', 'conflicts': [],
                'next_read_only_check': {'action': 'mod_conflicts', 'params': {'scan_id': 'a' * 32, 'offset': 20}},
                'uninspected': [{'path': 'missing.dds', 'reason': 'file changed'}]}
        job = {'action': 'mod_conflicts', 'job_id': 'read1', 'status': 'done', 'result': page}
        bridge.call.return_value = page
        bridge.job.return_value = job
        for count in range(3):
            with self.subTest(count=count):
                original = deepcopy(job)
                for tool, args in [('mo2_inspect', {'action': 'mod_conflicts'}), ('mo2_job', {'job_id': 'read1'})]:
                    full = call(bridge, tool, **args)
                    options = {'compact': True}
                    small = call(bridge, tool, **args, **({'params': options} if tool == 'mo2_inspect' else options))
                    self.assertFalse(full['isError'] or small['isError'])
                    if count < 2:
                        self.assertEqual(full, small)
                    else:
                        text = small['content'][0]['text']
                        self.assertLess(len(text.encode()), len(full['content'][0]['text'].encode()))
                        projected = json.loads(text)
                        rows = projected if tool == 'mo2_inspect' else projected['result']
                        scope = rows.pop('origin_scope')
                        for item in rows['conflicts']:
                            self.assertNotIn('scope', item)
                            item['scope'] = scope
                        self.assertEqual(rows, page)
                self.assertEqual(job, original)
                bridge.call.assert_called_with('mod_conflicts', {}, timeout=10)
                bridge.job.assert_called_with('read1')
            page['conflicts'].append({'scope': 'current origins', 'path': f'x/{count}.dds',
                                      'winner_evidence': 'loose', 'current_winner': 'Ž',
                                      'winning_physical_path': f'D:\\Ž\\x\\{count}.dds'})


class RemovedActionTests(unittest.TestCase):
    setUpClass = classmethod(recovery.PluginRecoveryTests.setUpClass.__func__)
    setUp = recovery.PluginRecoveryTests.setUp
    tearDown = recovery.PluginRecoveryTests.tearDown
    _transport_connections = recovery.PluginRecoveryTests._transport_connections

    def test_stale_client_gets_definite_no_job_from_real_bridge_transport(self):
        bridge, connections = self._transport_connections()
        # A stale client doesn't know this read was retired. Only the server rejects it.
        with (connections as connect, patch.object(client, 'removed_action_message', return_value=None),
              self.assertRaises(client.BridgeOperationError) as failed):
            bridge.call('preview_recovery_cleanup')
        self.assertNotIsInstance(failed.exception, client.BridgePendingError)
        failure = failed.exception.failure
        self.assertEqual((failure['phase'], failure['http_status'], failure['error_code']),
                         ('submit', 410, 'action_removed'))
        self.assertIn('recovery_storage', failure['message'])
        self.assertIs(failure['attempt_sent'], True)
        self.assertIs(failure['attempt_submitted'], False)
        self.assertIs(failure['pending'], False)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertNotIn('job_id', failure)
        self.assertEqual(self.owner.jobs, {})
        self.assertTrue(self.owner.pending.empty())
        connect.assert_called_once()

    def test_410_does_not_clear_a_prior_write_under_the_same_id(self):
        bridge, connections = self._transport_connections()
        params = dict(expected_profile='Fixture', expected_revision='r', request_id='earlier')
        with connections as connect:
            bridge.submit('write_config', request_id='earlier')
            previous = deepcopy(dict(self.owner.jobs))
            # Simulate the next bridge retiring a currently advertised write.
            with patch.dict(self.owner.enqueue.__globals__, removed_action_message=lambda action: 'Retired action'):
                reply = call(bridge, 'mo2_change', action='write_config', params=params)
        self.assertTrue(reply['isError'])
        failure = json.loads(reply['content'][0]['text'])
        self.assertEqual((failure.get('http_status'), failure.get('error_code')), (410, 'action_removed'))
        self.assertIs(failure['attempt_sent'], True)
        self.assertIs(failure['attempt_submitted'], False)
        self.assertIs(failure['pending'], True)
        self.assertIs(failure['changes_may_have_occurred'], True)
        self.assertEqual((failure['job_id'], failure['outcome']), ('earlier', 'unknown'))
        self.assertEqual(failure['next_read_only_check'], {'tool': 'mo2_job', 'params': {'job_id': 'earlier'}})
        self.assertEqual(self.owner.jobs, previous)
        self.assertEqual(self.owner.pending.qsize(), 1)
        self.assertEqual(connect.call_count, 2)


class AmbiguousRefusalTests(unittest.TestCase):
    setUp = recovery.ClientLocalPreflightTests.setUp
    _valid_session = recovery.ClientLocalPreflightTests._valid_session
    _response_socket = recovery.ClientLocalPreflightTests._response_socket

    def test_malformed_wrong_id_or_wrong_status_never_rules_out_submission(self):
        self._valid_session()
        payload = dict(error='Retired', error_code='action_removed', request_id='earlier', submitted=False)
        raw = json.dumps(payload).encode()
        cases = [(400, raw), (403, raw), (503, raw), (410, b'not JSON'), (410, b'null'),
                 (410, b'{"submitted": true,' + raw[1:])]
        for change in (dict(submitted=0), dict(submitted=True), dict(submitted=None),
                       dict(request_id='other'), dict(error_code='queue_full')):
            cases.append((410, json.dumps({**payload, **change}).encode()))
        for key in ('submitted', 'request_id', 'error_code'):
            cases.append((410, json.dumps({k: v for k, v in payload.items() if k != key}).encode()))
        for status, body in cases:
            with self.subTest(status=status, body=body):
                sock = self._response_socket(f'HTTP/1.1 {status} Error\r\nConnection: close\r\n\r\n'.encode() + body)
                with (patch('socket.create_connection', return_value=sock) as connect,
                      self.assertRaises(client.BridgePendingError) as raised):
                    self.client.call('write_config', request_id='earlier')
                failure = raised.exception.failure
                self.assertEqual((failure['job_id'], failure['http_status']), ('earlier', status))
                self.assertIs(failure['pending'], True)
                self.assertIs(failure['changes_may_have_occurred'], True)
                self.assertNotIn('attempt_submitted', failure)
                connect.assert_called_once()


def zipapp(files, record):
    output = io.BytesIO()
    with ZipFile(output, 'w') as archive:
        for name, raw in files.items():
            archive.writestr(name, raw)
        archive.writestr('.bridge-connector.json', record)
    return output.getvalue()


def receipt(files, version, mo2):
    return json.dumps({'format': 1, 'version': version, 'mo2': str(mo2),
                       'files': {name: sha256(raw).hexdigest() for name, raw in files.items()}}).encode()


class ConnectorPackageTests(unittest.TestCase):
    setUp = fixtures.StableConnectorTests.setUp
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install

    def test_exact_client_inventory_full_component_and_rejection_before_any_swap(self):
        self.install()
        destination = self.mo2 / 'plugins/mo2_codex_bridge'
        installed = setup.inventory(destination)
        self.assertEqual(set(setup.code_inventory(installed)), setup.REQUIRED)
        with ZipFile(self.server) as archive:
            self.assertCountEqual(archive.namelist(), MEMBERS)
            files = {key: archive.read(key) for key in MEMBERS - {'.bridge-connector.json'}}
            original = archive.read('.bridge-connector.json')
            self.assertEqual(json.loads(original), json.loads(receipt(files, setup.VERSION, self.mo2)))
        damaged = [zipapp({**files, key: raw + b' '}, original) for key, raw in files.items()]
        for key, raw in files.items():
            altered = {**files, key: raw + b'\n# changed\n'}
            damaged.append(zipapp(altered, receipt(altered, setup.VERSION, self.mo2)))
        for altered in ({**files, 'mo2_codex_bridge/plugin.py': b'# unexpected'},
                        {name: raw for name, raw in files.items() if name != 'mo2_codex_bridge/__init__.py'}):
            damaged.append(zipapp(altered, receipt(altered, setup.VERSION, self.mo2)))
        damaged.append(zipapp(files, b'{"format": 99,' + original[1:]))
        for index, blob in enumerate(damaged):
            with self.subTest(case=index):
                self.server.write_bytes(blob)
                with (patch.object(setup, 'atomic_bytes') as write, patch.object(setup, 'install') as swap,
                      self.assertRaisesRegex(ValueError, 'unfamiliar or modified')):
                    self.install()
                write.assert_not_called()
                swap.assert_not_called()
                self.assertEqual(self.server.read_bytes(), blob)
                self.assertEqual(setup.inventory(destination), installed)

    def test_old_full_connector_rolls_back_byte_for_byte_then_upgrades_to_six_members(self):
        old = '0.4.6'
        source = self.make_release('full release', version=old)
        files = {'mo2_codex_bridge/' + name: (source / 'mo2_codex_bridge' / name).read_bytes()
                 for name in setup.REQUIRED}
        files.update({'__main__.py': (source / 'mcp_server.py').read_bytes(),
                      'client.py': (source / 'client.py').read_bytes(), 'LICENSE': (source / 'LICENSE').read_bytes()})
        full = zipapp(files, receipt(files, old, self.mo2))
        with patch.object(setup, 'VERSION', old), patch.object(setup, 'connector_payload', return_value=full):
            self.install(source)
        destination = self.mo2 / 'plugins/mo2_codex_bridge'
        previous = setup.inventory(destination)
        self.assertEqual(setup.connector_version(self.server.read_bytes(), self.mo2), old)
        failure = setup.SetupInstallError('fixture refusal', {'installed': False})
        with patch.object(setup, 'install', side_effect=failure), self.assertRaises(setup.SetupInstallError) as failed:
            self.install()
        self.assertEqual(self.server.read_bytes(), full)
        self.assertEqual(Path(failed.exception.details['connector_backup']).read_bytes(), full)
        self.assertEqual(setup.inventory(destination), previous)
        result = self.install()
        self.assertEqual(Path(result['connector_backup']).read_bytes(), full)
        self.assertEqual(setup.inventory(Path(result['backup']) / 'component'), previous)
        with ZipFile(self.server) as installed:
            self.assertCountEqual(installed.namelist(), MEMBERS)
        self.assertEqual(setup.connector_version(self.server.read_bytes(), self.mo2), setup.VERSION)
