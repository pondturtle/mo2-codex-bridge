"""Paired setup must survive real process death with both original references."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_stable_connector_setup as fixtures

setup = fixtures.setup


def interrupt_child(point, version, component_pin):
    # The only accepted layout is the empty-executable fixture below.
    root = Path.cwd().resolve()
    mo2 = root / 'Fixture MO2'
    config = root / 'fixture-home/.mo2-codex-bridge/config.json'
    source = root / 'next'
    destination = mo2 / 'plugins/mo2_codex_bridge'
    server = config.parent / 'connector' / setup.CONNECTOR
    if ((root / 'fixture-only').read_bytes() != b'disposable-pair'
            or (mo2 / 'ModOrganizer.exe').stat().st_size != 0):
        raise RuntimeError('A disposable installer fixture is required')
    replace = os.replace

    def stop_after_move(src, dst):
        if not all(Path(p).resolve().is_relative_to(root) for p in (src, dst)):
            raise AssertionError('Installer left the fixture')
        replace(src, dst)
        moved = Path(dst)
        if ((point == 'pending' and moved.name == 'setup-pending.json')
                or (point == 'connector' and moved == server)
                or (point == 'retirement' and moved.name == 'retired-component')
                or (point == 'activation' and moved == destination)
                or (point == 'journal' and moved.name == 'setup-journal.json'
                    and json.loads(moved.read_bytes())['installed'])):
            os._exit(87)  # No Python cleanup or in-process rollback.

    with (patch.object(setup, 'VERSION', version), patch.object(setup, 'COMPONENT_SHA256', component_pin),
          patch.object(setup, 'ensure_mo2_closed'), patch.object(setup.os, 'replace', stop_after_move)):
        setup.install_with_connector(mo2, source, config)
    raise AssertionError('Interruption was never reached')


@unittest.skipUnless(os.name == 'nt', 'Permanent connector uses Windows file locking')
class InterruptedSetupTests(unittest.TestCase):
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install

    def setUp(self):
        fixtures.StableConnectorTests.setUp(self)
        self.destination = self.mo2 / 'plugins/mo2_codex_bridge'
        self.pending = self.mo2 / 'plugins/data/mo2_codex_bridge/setup-pending.json'
        (self.root / 'fixture-only').write_bytes(b'disposable-pair')

    def upgrade(self, *, same=False):
        self.install()
        self.previous = setup.inventory(self.destination)
        self.connector = self.server.read_bytes()
        self.version = setup.VERSION if same else fixtures.NEWER_VERSION
        self.next = self.make_release('next', version=self.version)

    def stop(self, point):
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home),
                   APPDATA=str(self.home), LOCALAPPDATA=str(self.home))
        child = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--stop', point,
                                self.version, self.fixture_hashes[self.next]],
                               executable=sys.executable, cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(child.returncode, 87, child.stderr[-1500:])
        return json.loads(self.pending.read_bytes())

    def recover(self):
        with (patch.object(setup, 'VERSION', self.version),
              patch.object(setup, 'codex_registration', side_effect=AssertionError('unexpected registration'))):
            result = self.install(self.next, register_codex=True)
        self.assertTrue(result['installed'])
        self.assertTrue(result['interrupted_setup_resumed'])
        self.assertNotIn('error', result)
        self.assertFalse(self.pending.exists())
        self.assertEqual(setup.connector_version(self.server.read_bytes(), self.mo2), self.version)
        self.assertEqual(json.loads((self.destination / setup.RECORD).read_bytes())['version'], self.version)
        return result

    def test_multiple_kills_repeat_the_same_pair_without_new_backups(self):
        self.upgrade()
        original_identity = setup.component_identity(self.destination, self.mo2)
        record = self.stop('pending')
        backup = Path(record['backup'])
        connector = Path(record['connector_backup'])
        for point in ('connector', 'retirement', 'activation', 'journal'):
            with self.subTest(point=point):
                self.assertEqual(self.stop(point), record)
                self.assertEqual(json.loads((backup / 'paired-recovery.json').read_bytes()), record)
                self.assertEqual(connector.read_bytes(), self.connector)
                self.assertEqual(setup.inventory(backup / 'component'), self.previous)
                self.assertEqual(self.destination.exists(), point != 'retirement')
                self.assertEqual(setup.component_identity(
                    self.destination if point == 'connector' else backup / 'retired-component', self.mo2),
                    original_identity)
        installed_identity = setup.component_identity(self.destination, self.mo2)
        report = self.recover()
        self.assertEqual(report['backup'], str(backup))
        self.assertEqual(report['connector_backup'], str(connector))
        self.assertEqual(setup.component_identity(self.destination, self.mo2), installed_identity)
        self.assertEqual(setup.inventory(backup / 'component'), self.previous)
        self.assertEqual(connector.read_bytes(), self.connector)

    def test_receipt_write_failure_after_activation_keeps_pair_and_marker(self):
        self.upgrade()
        record = self.stop('activation')
        previous = (setup.component_state(self.destination, self.mo2), self.server.read_bytes())
        initial = (Path(record['backup']) / 'setup-journal.json').read_bytes()
        with (patch.object(setup, 'VERSION', self.version),
              patch.object(setup, 'atomic_json', side_effect=OSError('receipt unavailable')) as write,
              patch.object(setup, 'configure', side_effect=AssertionError('pending setup configured'))):
            report = self.install(self.next, register_codex=True)
        self.assertTrue(report['installed'])
        self.assertIn('receipt unavailable', report['error'])
        self.assertEqual(report['pending_setup'], str(self.pending))
        self.assertEqual(report['registration'], 'not attempted')
        self.assertEqual(report['backup'], record['backup'])
        self.assertEqual(report['connector_backup'], record['connector_backup'])
        self.assertEqual(json.loads(self.pending.read_bytes()), record)
        self.assertEqual((Path(record['backup']) / 'setup-journal.json').read_bytes(), initial)
        self.assertEqual((setup.component_state(self.destination, self.mo2), self.server.read_bytes()), previous)
        self.assertTrue(write.call_args.args[1]['installed'])
        self.assertEqual(self.recover()['backup'], record['backup'])

    def test_first_install_remembers_absence_after_connector_swap(self):
        self.version = setup.VERSION
        self.next = self.make_release('next')
        record = self.stop('connector')
        self.assertFalse(self.destination.exists())
        report = self.recover()
        self.assertEqual(report['backup'], record['backup'])
        self.assertIsNone(report['connector_backup'])
        self.assertFalse((Path(report['backup']) / 'component').exists())

    def test_identical_reinstall_distinguishes_retired_and_activated_folders(self):
        self.upgrade(same=True)
        original = setup.component_identity(self.destination, self.mo2)
        record = self.stop('retirement')
        self.assertFalse(self.destination.exists())
        result = self.recover()
        self.assertEqual(result['backup'], record['backup'])
        self.assertIsNone(result['connector_backup'])
        self.assertEqual(self.connector, self.server.read_bytes())
        self.assertEqual(setup.component_identity(Path(result['backup']) / 'retired-component', self.mo2), original)
        self.assertNotEqual(setup.component_identity(self.destination, self.mo2), original)

    def test_changed_evidence_blocks_replay_and_component_only_cannot_bypass(self):
        self.upgrade()
        record = self.stop('retirement')
        backup = Path(record['backup'])
        stage = backup.parent.parent / 'setup-staging' / backup.name
        with (patch.object(setup, 'VERSION', self.version),
              patch.object(setup, 'COMPONENT_SHA256', self.fixture_hashes[self.next]),
              self.assertRaisesRegex(ValueError, 'interrupted paired setup')):
            setup.install(self.mo2, self.next)
        files = [Path(record['connector_backup']), backup / 'component/plugin.py',
                 backup / 'retired-component/plugin.py', stage / 'plugin.py',
                 backup / 'paired-recovery.json', self.pending]
        for path in files:
            with self.subTest(path=path):
                original = path.read_bytes()
                changed = original + b'altered'
                path.write_bytes(changed)
                with (patch.object(setup, 'VERSION', self.version),
                      patch.object(setup, 'atomic_bytes', side_effect=AssertionError('unexpected write')),
                      self.assertRaisesRegex(setup.SetupInstallError, 'keep MO2 closed')):
                    self.install(self.next)
                self.assertEqual(path.read_bytes(), changed)
                self.assertFalse(self.destination.exists())
                path.write_bytes(original)
        self.assertEqual(self.recover()['backup'], str(backup))

    def test_same_bytes_at_replaced_destination_cannot_revive_old_intent(self):
        self.upgrade()
        record = self.stop('connector')
        self.destination.rename(self.root / 'held')
        shutil.copytree(self.root / 'held', self.destination)
        alternate = setup.component_identity(self.destination, self.mo2)
        with (patch.object(setup, 'VERSION', self.version), self.assertRaisesRegex(setup.SetupInstallError, 'keep MO2 closed')):
            self.install(self.next)
        self.assertEqual(setup.component_identity(self.destination, self.mo2), alternate)
        self.assertEqual(json.loads(self.pending.read_bytes()), record)
        self.assertEqual(setup.inventory(self.destination), self.previous)


if __name__ == '__main__' and sys.argv[1:2] == ['--stop']:
    interrupt_child(*sys.argv[2:])
