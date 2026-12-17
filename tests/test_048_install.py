"""Offline installer interruption, manifest and launcher regression checks."""
import io
from contextlib import ExitStack
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

import test_stable_connector_setup as fixtures

setup = fixtures.setup
MODULES = {'__init__.py', 'common.py', 'plugin.py'}


def stop_component_child(point, pin):
    """Use the real filesystem, with no exception handler or cleanup on interruption."""
    root = Path.cwd().resolve()
    mo2 = root / 'Fixture MO2'
    destination = mo2 / 'plugins/mo2_codex_bridge'
    source = root / 'versioned release 1'
    if ((root / 'fixture-only').read_bytes() != b'disposable-component'
            or (mo2 / 'ModOrganizer.exe').stat().st_size != 0):
        raise RuntimeError('Expected an isolated setup fixture')
    replace = os.replace

    write = setup.atomic_json

    def fail_receipt(path, value):
        if point in ('failed-copy', 'restored') and value.get('installed'):
            raise OSError('final receipt fault')
        write(path, value)

    def stop_after(src, dst):
        if not all(Path(p).resolve().is_relative_to(root) for p in (src, dst)):
            raise AssertionError('Installer left the fixture')
        replace(src, dst)
        moved = Path(dst)
        if ((point == 'intent' and moved.name == 'setup-pending.json')
                or (point == 'prepared' and moved.name == 'setup-journal.json'
             and not json.loads(moved.read_bytes())['installed'])
                or (point == 'retired' and moved.name == 'retired-component')
                or (point == 'failed-copy' and moved.name == 'failed-component')
                or (point == 'restored' and moved == destination and Path(src).name == 'retired-component')
                or (point == 'active' and moved == destination)
                or (point == 'receipt' and moved.name == 'setup-journal.json'
                    and json.loads(moved.read_bytes())['installed'])):
            os._exit(87)

    with (patch.object(setup, 'REQUIRED', MODULES), patch.object(setup, 'COMPONENT_SHA256', pin),
          patch.object(setup, 'atomic_json', fail_receipt),
          patch.object(setup, 'ensure_mo2_closed'), patch.object(setup.os, 'replace', stop_after)):
        setup.install(mo2, source)
    raise AssertionError('Expected an interruption')


class InstallerFixture(unittest.TestCase):
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install

    def setUp(self):
        self.enterContext(patch.object(setup, 'REQUIRED', MODULES))
        fixtures.StableConnectorTests.setUp(self)
        self.enterContext(patch.object(setup, 'COMPONENT_SHA256', self.fixture_hashes[self.source]))
        self.enterContext(patch.object(setup, '__file__', str(self.source / 'setup.py')))
        self.enterContext(patch.object(Path, 'home', return_value=self.home))
        self.destination = self.mo2 / 'plugins/mo2_codex_bridge'
        self.pending = self.mo2 / 'plugins/data/mo2_codex_bridge/setup-pending.json'
        (self.root / 'fixture-only').write_bytes(b'disposable-component')

    def cli(self, *args):
        with patch('builtins.print') as output:
            code = setup.main(['--mo2', str(self.mo2), *args])
        return code, json.loads(output.call_args.args[0])


class ComponentOnlyRecoveryTests(InstallerFixture):
    def component(self):
        with (patch.object(setup, 'configure') as configure,
              patch.object(setup, 'connector_install_lock') as client,
              patch.object(setup, 'codex_registration') as register):
            result = self.cli('--component-only')
        configure.assert_not_called()
        client.assert_not_called()
        register.assert_not_called()
        self.assertFalse(self.config.parent.exists())
        return result

    def stop(self, point):
        env = dict(os.environ, USERPROFILE=str(self.home), HOME=str(self.home),
                   APPDATA=str(self.home), LOCALAPPDATA=str(self.home))
        child = subprocess.run([sys.executable, '-B', str(Path(__file__).resolve()), '--stop', point,
                                self.fixture_hashes[self.source]], executable=sys.executable,
                               cwd=self.root, env=env, capture_output=True, timeout=60)
        self.assertEqual(child.returncode, 87, child.stderr[-1500:])
        self.assertTrue(self.pending.exists())
        record = json.loads(self.pending.read_bytes())
        self.assertEqual(record['mode'], 'component-only')
        folder = Path(record['backup'])
        self.assertEqual(self.pending.read_bytes(), (folder / 'component-recovery.json').read_bytes())
        return folder

    def test_kills_around_both_moves_and_receipt_reuse_original_same_version_backup(self):
        self.assertEqual(self.component()[0], 0)
        original = setup.component_state(self.destination, self.mo2)
        folder = self.stop('intent')
        self.assertFalse((folder / 'setup-journal.json').exists())
        self.assertEqual(self.stop('prepared'), folder)
        self.assertEqual(setup.component_state(self.destination, self.mo2), original)
        self.assertEqual(self.stop('retired'), folder)
        self.assertFalse(self.destination.exists())
        self.assertEqual(self.stop('active'), folder)
        active = setup.component_state(self.destination, self.mo2)
        self.assertNotEqual(active[0], original[0])
        self.assertEqual(active[1], original[1])
        self.assertEqual(self.stop('receipt'), folder)
        code, result = self.component()
        self.assertEqual(code, 0)
        self.assertTrue(result['interrupted_setup_resumed'])
        self.assertEqual(result['backup'], str(folder))
        self.assertEqual(setup.component_state(self.destination, self.mo2), active)
        self.assertEqual(setup.component_state(folder / 'retired-component', self.mo2), original)
        self.assertEqual(setup.inventory(folder / 'component'), original[1])
        self.assertEqual(len(list(folder.parent.iterdir())), 2)
        self.assertFalse(self.pending.exists())

    def test_failed_closure_check_after_retirement_keeps_stage_and_recovery_link(self):
        self.assertEqual(self.component()[0], 0)
        original = setup.component_state(self.destination, self.mo2)

        def closed():
            if not self.destination.exists():
                raise ValueError('MO2 opened')

        with patch.object(setup, 'ensure_mo2_closed', side_effect=closed):
            code, failure = self.component()
        self.assertEqual(code, 1)
        self.assertIn('manual recovery', failure['recovery'])
        self.assertTrue(self.pending.exists())
        self.assertEqual(setup.inventory(Path(failure['staging_path'])), failure['staged_component'])
        code, result = self.component()
        self.assertEqual(code, 0)
        self.assertEqual(result['backup'], failure['backup'])
        self.assertEqual(result['original_component'], original[1])
        self.assertEqual(setup.component_state(Path(result['retired_component']), self.mo2), original)
        self.assertFalse(self.pending.exists())

    def test_first_activation_failed_resumed_receipt_and_busy_marker_keep_prior_absence(self):
        folder = self.stop('active')
        identity = setup.component_state(self.destination, self.mo2)
        journal = folder / 'setup-journal.json'
        initial = journal.read_bytes()
        with patch.object(setup, 'atomic_json', side_effect=PermissionError('receipt busy')):
            code, report = self.component()
        self.assertEqual(code, 2)
        self.assertIn('receipt busy', report['error'])
        self.assertEqual(report['backup'], str(folder))
        self.assertEqual(journal.read_bytes(), initial)
        self.assertTrue(self.pending.exists())
        with patch.object(setup, '_remove_pending', side_effect=PermissionError('marker busy')):
            code, report = self.component()
        self.assertEqual(code, 2)
        self.assertIn('marker busy', report['error'])
        self.assertTrue(self.pending.exists())
        self.assertEqual(report['backup'], str(folder))
        code, report = self.component()
        self.assertEqual(code, 0)
        self.assertIsNone(report['original_component'])
        self.assertEqual(report['backup'], str(folder))
        self.assertEqual(setup.component_state(self.destination, self.mo2), identity)
        self.assertFalse((folder / 'component').exists())
        self.assertFalse(self.pending.exists())

    def test_different_mode_package_or_same_byte_replacement_refuse_with_original_path(self):
        self.assertEqual(self.component()[0], 0)
        folder = self.stop('retired')
        marker = self.pending.read_bytes()
        saved = folder / 'component'
        held = self.root / 'held'
        other = self.make_release('other', version=fixtures.NEWER_VERSION)
        with (patch.object(setup, 'atomic_bytes') as write, patch.object(setup, 'codex_registration') as register,
              patch.object(setup.os, 'replace') as swap):
            code, refusal = self.cli('--register-codex')
            self.assertEqual(code, 1)
            self.assertIn('component-only', refusal['message'])
            self.assertEqual(refusal['backup'], str(folder))
            self.assertFalse(self.config.parent.exists())
            with (patch.object(setup, 'VERSION', fixtures.NEWER_VERSION),
                  patch.object(setup, '__file__', str(other / 'setup.py')),
                  patch.object(setup, 'COMPONENT_SHA256', self.fixture_hashes[other])):
                code, refusal = self.component()
            self.assertEqual(code, 1)
            self.assertEqual(refusal['backup'], str(folder))
            saved.rename(held)
            shutil.copytree(held, saved)
            code, refusal = self.component()
            self.assertEqual(code, 1)
            self.assertEqual(refusal['backup'], str(folder))
            self.assertEqual(self.pending.read_bytes(), marker)
            self.assertFalse(self.destination.exists())
            write.assert_not_called()
            register.assert_not_called()
            swap.assert_not_called()
        saved.rename(self.root / 'alternate')
        held.rename(saved)
        self.assertEqual(self.component()[1]['backup'], str(folder))

    def test_clean_caught_rollback_retires_marker_and_preserves_backup(self):
        self.assertEqual(self.component()[0], 0)
        original = setup.component_state(self.destination, self.mo2)
        write = setup.atomic_json

        def fail(path, value):
            if value.get('installed'):
                raise OSError('final receipt fault')
            write(path, value)

        with patch.object(setup, 'atomic_json', fail):
            code, report = self.component()
        self.assertEqual(code, 1)
        self.assertIn('restored and verified', report['recovery'])
        self.assertEqual(setup.component_state(self.destination, self.mo2), original)
        self.assertEqual(setup.inventory(Path(report['backup']) / 'component'), original[1])
        self.assertFalse(self.pending.exists())
        self.assertEqual(self.component()[0], 0)

    def check_rollback_stop(self, point):
        self.assertEqual(self.component()[0], 0)
        original = setup.component_state(self.destination, self.mo2)
        folder = self.stop(point)
        prior = self.destination if point == 'restored' else folder / 'retired-component'
        failed = setup.component_state(folder / 'failed-component', self.mo2)
        self.assertEqual(failed[1], original[1])
        self.assertNotEqual(failed[0], original[0])
        pending = self.pending.read_bytes()
        with patch.object(setup.os, 'replace', side_effect=AssertionError):
            code, refusal = self.component()
        self.assertEqual(code, 1)
        self.assertIn('Rollback interrupted', refusal['message'])
        self.assertEqual(refusal['backup'], str(folder))
        self.assertEqual(self.pending.read_bytes(), pending)
        self.assertEqual(setup.component_state(prior, self.mo2), original)
        self.assertEqual(setup.component_state(folder / 'failed-component', self.mo2), failed)
        self.assertEqual(setup.inventory(folder / 'component'), original[1])

    def test_interruption_after_failed_activation_retired(self):
        self.check_rollback_stop('failed-copy')

    def test_interruption_after_rollback_restored(self):
        self.check_rollback_stop('restored')

    def test_conflicting_receipt_and_parallel_retry_never_replace_evidence(self):
        folder = self.stop('active')
        receipt = folder / 'setup-journal.json'
        original = receipt.read_bytes()
        receipt.write_bytes(b'{"other": true}')
        active = setup.component_state(self.destination, self.mo2)
        with patch.object(setup, 'atomic_bytes') as write:
            code, refusal = self.component()
        write.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(refusal['backup'], str(folder))
        self.assertEqual(receipt.read_bytes(), b'{"other": true}')
        receipt.write_bytes(original)
        verify = setup._verify_active_component
        retries = []

        def contest(*args):
            verify(*args)
            with patch.object(setup, 'atomic_bytes') as write:
                retries.append(self.component())
            write.assert_not_called()

        with patch.object(setup, '_verify_active_component', contest):
            code, report = self.component()
        self.assertEqual(code, 0)
        self.assertEqual(report['backup'], str(folder))
        (retry, refusal), = retries
        self.assertEqual(retry, 1)
        self.assertIn('claim', refusal['message'])
        self.assertEqual(refusal['backup'], str(folder))
        self.assertEqual(setup.component_state(self.destination, self.mo2), active)
        self.assertFalse(self.pending.exists())


class ManifestTests(InstallerFixture):
    def legacy(self, version):
        self.destination.mkdir(exist_ok=True)
        common = self.destination / 'common.py'
        common.write_bytes(f'VERSION = {version!r}\n'.encode())
        return {'version': version, 'files': {'common.py': setup.digest(common.read_bytes())}}

    def test_explicit_and_installed_duplicate_keys_refuse_before_any_swap(self):
        record = self.legacy('0.3.9')
        version = '"version": "0.3.9"'
        file = '"common.py": "' + record['files']['common.py'] + '"'
        for key, wrong in ((version, '"version": "0.5.0"'), (file, '"common.py": "' + 'a' * 64 + '"')):
            for duplicate in (key + ', ' + wrong, wrong + ', ' + key, key + ', ' + key):
                raw = json.dumps(record).replace(key, duplicate).encode()
                for explicit in (True, False):
                    with self.subTest(key=key.split(':')[0], explicit=explicit, first=duplicate[:20]), ExitStack() as case:
                        path = self.root / 'reviewed.json' if explicit else self.destination / setup.RECORD
                        path.write_bytes(raw)
                        case.callback(path.unlink)
                        args = ['--expected-current-manifest', str(path)] if explicit else []
                        before = setup.component_state(self.destination, self.mo2)
                        with (patch.object(setup, 'atomic_bytes') as write,
                              patch.object(setup, '_stage_component', side_effect=AssertionError('accepted ambiguous manifest')) as swap,
                              patch.object(setup, 'codex_registration') as register,
                              self.assertRaisesRegex(ValueError, 'Duplicate')):
                            self.cli('--register-codex', *args)
                        write.assert_not_called()
                        swap.assert_not_called()
                        register.assert_not_called()
                        self.assertEqual(setup.component_state(self.destination, self.mo2), before)
                        self.assertEqual(path.read_bytes(), raw)
                        self.assertFalse(self.server.exists())
                        self.assertFalse(self.pending.exists())

    def test_connector_record_nested_duplicate_refuses_even_if_last_hash_matches(self):
        self.install()
        original = self.server.read_bytes()
        before = setup.component_state(self.destination, self.mo2)
        altered = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(original)) as archive, zipfile.ZipFile(altered, 'w') as changed:
            for name in archive.namelist():
                raw = archive.read(name)
                if name == setup.CONNECTOR_RECORD:
                    raw = raw.replace(b'"files": {', b'"files": {"client.py": "wrong", ')
                    self.assertIn(b'wrong', raw)
                changed.writestr(name, raw)
        self.server.write_bytes(altered.getvalue())
        with (patch.object(setup, 'atomic_bytes') as write, patch.object(setup, 'codex_registration') as register,
              self.assertRaisesRegex(ValueError, 'unfamiliar or modified')):
            self.install(register_codex=True)
        self.assertEqual(setup.component_state(self.destination, self.mo2), before)
        self.assertEqual(self.server.read_bytes(), altered.getvalue())
        write.assert_not_called()
        register.assert_not_called()

    def test_reviewed_manifest_version_rules_and_valid_legacy_controls(self):
        path = self.root / 'reviewed.json'
        args = ['--component-only', '--expected-current-manifest', str(path)]
        for version in ('0.3.9-rc.0', '0.3.9-local', '0.3.9.4.0', '9.0.0'):
            with self.subTest(version=version):
                path.write_bytes(json.dumps(self.legacy(version)).encode())
                with patch.object(setup, 'atomic_bytes') as write, self.assertRaises(ValueError):
                    self.cli(*args)
                write.assert_not_called()
        for index, version in enumerate(('0.3.9-rc.1', '0.3.9-local.1-candidate.3', '0.3.9.4')):
            with self.subTest(version=version):
                record = self.legacy(version)
                path.write_bytes(json.dumps(record).encode())
                code, report = self.cli(*args)
                self.assertEqual(code, 0)
                self.assertEqual(setup.code_inventory(report['original_component']), record['files'])
                self.destination.rename(self.root / f'installed-{index}')


class LauncherTests(InstallerFixture):
    entry = fixtures.StableConnectorTests.entry
    run_result = fixtures.StableConnectorTests.run_result
    missing = fixtures.StableConnectorTests.missing

    def test_manual_ambiguous_launchers_preserved_byte_for_byte_with_next_check(self):
        self.install()
        wrapper = self.root / 'fixture-wrapper.exe'
        wrapper.write_bytes(b'Not executable')
        for command, prefix in ((sys.executable, ['-V']), (sys.executable, ['other.py']),
                                (sys.executable, ['-m', 'module']), (str(wrapper), [])):
            with self.subTest(command=Path(command).name, prefix=prefix):
                entry = self.entry(command=command)['transport']
                entry['args'] = prefix + entry['args'][-3:]
                raw = json.dumps({'mcpServers': {'mo2_bridge': entry}}, indent=3).encode()
                self.mcp.write_bytes(raw)
                identity = self.mcp.stat().st_ino
                with patch.object(setup.subprocess, 'run') as launch:
                    code, report = self.cli()
                launch.assert_not_called()
                self.assertEqual(code, 0)
                self.assertEqual(report.get('manual_launcher'), 'preserved; unverified')
                self.assertIn('connector version', report['next_step'])
                self.assertNotIn(str(self.mcp), report['files_written'])
                self.assertEqual((self.mcp.read_bytes(), self.mcp.stat().st_ino), (raw, identity))

    def test_registered_wrong_prefix_or_wrapper_gets_one_lookup_and_no_replacement(self):
        wrapper = self.root / 'fixture-wrapper.exe'
        wrapper.touch()
        for command, prefix in ((sys.executable, ['-V']), (sys.executable, ['other.py']),
                                (str(wrapper), []), (sys.executable, ['-s', '-B'])):
            with self.subTest(command=Path(command).name, prefix=prefix):
                entry = self.entry(command=command)
                entry['transport']['args'] = prefix + entry['transport']['args'][-3:]
                with (patch.object(setup.shutil, 'which', return_value='fixture'),
                      patch.object(setup.subprocess, 'run', return_value=self.run_result(entry=entry)) as launch):
                    code, report = self.cli('--register-codex')
                self.assertEqual(code, 0)
                launch.assert_called_once()
                self.assertEqual(launch.call_args.args[0][2], 'get')
                if prefix == ['-s', '-B']:
                    self.assertEqual(report['registration'], 'preserved')
                    self.assertNotIn('launcher_check', report)
                else:
                    self.assertEqual(report['registration'], 'preserved; unverified')
                    self.assertIn('connector version', report['next_step'])

    def test_add_requires_supported_interpreter_and_prefix_even_on_matching_suffix(self):
        other = self.root / 'python.exe'
        other.touch()
        for command, prefix in ((sys.executable, ['-V']), (sys.executable, ['other.py']), (str(other), [])):
            with self.subTest(command=command, prefix=prefix):
                entry = self.entry(command=command)
                entry['transport']['args'] = prefix + entry['transport']['args'][-3:]
                responses = [self.missing(), self.run_result(), self.run_result(entry=entry)]
                with (patch.object(setup.subprocess, 'run', side_effect=responses) as launch,
                      self.assertRaisesRegex(ValueError, 'could not be verified')):
                    setup.codex_registration('fixture', self.server, self.mo2)
                self.assertEqual([call.args[0][2] for call in launch.call_args_list], ['get', 'add', 'get'])


if __name__ == '__main__' and sys.argv[1:2] == ['--stop']:
    stop_component_child(*sys.argv[2:])
