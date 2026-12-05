"""Verify manual connector registration and release-candidate ordering offline."""

import ast
import json
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_stable_connector_setup as fixtures


class ManualConnectorTests(unittest.TestCase):
    setUp = fixtures.StableConnectorTests.setUp
    make_mo2 = fixtures.StableConnectorTests.make_mo2
    make_release = fixtures.StableConnectorTests.make_release
    install = fixtures.StableConnectorTests.install

    def set_manual_command(self, command, **extra):
        manual = json.loads(self.mcp.read_bytes())
        manual['mcpServers']['mo2_bridge'].update(command=command, **extra)
        self.mcp.write_text(json.dumps(manual, indent=3), encoding='utf-8')
        return manual['mcpServers']['mo2_bridge']

    def test_missing_manual_interpreter_refuses_before_changing_either_component(self):
        setup = fixtures.setup
        previous = self.make_release('installed release', version='0.2.7')
        with patch.object(setup, 'VERSION', '0.2.7'):
            self.assertTrue(self.install(previous)['installed'])
        self.set_manual_command(str(self.root / 'missing-runtime' / 'python.exe'))
        component = self.mo2 / 'plugins/mo2_codex_bridge'
        before_component = setup.inventory(component)
        files = (self.server, self.mcp, self.config, self.server.parent / '.codex-plugin/plugin.json')
        before = {path: path.read_bytes() for path in files}
        with (patch.object(setup, 'atomic_bytes', wraps=setup.atomic_bytes) as write,
              patch.object(setup.subprocess, 'run') as launch):
            with self.assertRaisesRegex(ValueError, 'Registered Python executable is missing.*preserved'):
                self.install()
        write.assert_not_called()
        launch.assert_not_called()
        self.assertEqual(setup.inventory(component), before_component)
        self.assertEqual({path: path.read_bytes() for path in files}, before)
        self.assertFalse((self.config.parent / 'connector-backups').exists())

    def test_existing_relative_manual_wrapper_requires_a_verified_working_directory(self):
        setup = fixtures.setup
        self.assertTrue(self.install()['installed'])
        wrapper = self.root / 'runtime with spaces' / 'fixture-wrapper.exe'
        wrapper.parent.mkdir()
        wrapper.write_bytes(b'Fixture marker; must never be executed.')
        relative = str(wrapper.relative_to(self.root))
        self.set_manual_command(relative)
        with self.assertRaisesRegex(ValueError, 'Relative registered Python path could not be verified'):
            self.install()
        expected = self.set_manual_command(relative, cwd=str(self.root), env={'FIXTURE': 'keep'})
        with patch.object(setup.subprocess, 'run') as launch:
            result = self.install()
        launch.assert_not_called()
        self.assertEqual(result['configuration'], 'written')
        self.assertEqual(json.loads(self.mcp.read_bytes())['mcpServers']['mo2_bridge'], expected)
        self.assertEqual(wrapper.read_bytes(), b'Fixture marker; must never be executed.')

    def test_bare_manual_interpreter_respects_its_registered_path(self):
        setup = fixtures.setup
        self.assertTrue(self.install()['installed'])
        expected = self.set_manual_command('python', env={'Path': 'fixture-search-path'})
        with (patch.object(setup.shutil, 'which', return_value=sys.executable) as which,
              patch.object(setup.subprocess, 'run') as launch):
            result = self.install()
        which.assert_called_once_with('python', path='fixture-search-path')
        launch.assert_not_called()
        self.assertTrue(result['installed'])
        self.assertEqual(json.loads(self.mcp.read_bytes())['mcpServers']['mo2_bridge'], expected)


class ReleaseCandidateVersionTests(unittest.TestCase):
    def test_candidate_orders_after_previous_release_and_before_final(self):
        order = fixtures.setup.version_order
        versions = ['0.2.9', '0.3.0-rc.1', '0.3.0-rc.2', '0.3.0-rc.10', '0.3.0', '0.3.1']
        try:
            actual = sorted(versions[::-1], key=order)
        except ValueError as error:
            self.fail(str(error))
        self.assertEqual(actual, versions)
        with patch.object(fixtures.setup, 'VERSION', '0.3.0-rc.1'):
            fixtures.setup.refuse_downgrade('0.2.9', 'fixture component')
            with self.assertRaisesRegex(ValueError, 'implicit downgrade'):
                fixtures.setup.refuse_downgrade('0.3.0', 'fixture component')
        with patch.object(fixtures.setup, 'VERSION', '0.3.0'):
            fixtures.setup.refuse_downgrade('0.3.0-rc.1', 'fixture component')

    def test_local_and_revision_ordering_still_works(self):
        order = fixtures.setup.version_order
        versions = ['0.1.3', '0.1.3-local.9-candidate.9', '0.1.3-local.9-candidate.10',
                    '0.1.3-local.9', '0.2.4', '0.2.4.1']
        self.assertEqual(sorted(versions[::-1], key=order), versions)

    def test_native_plugin_version_keeps_release_candidate_suffix(self):
        source = fixtures.ROOT / 'mo2_codex_bridge/plugin.py'
        cls, = [node for node in ast.parse(source.read_bytes()).body
                if isinstance(node, ast.ClassDef) and node.name == 'BridgePlugin']
        version, = [node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == 'version']
        constructor = Mock()
        mobase = SimpleNamespace(VersionInfo=constructor, ReleaseType=SimpleNamespace(FINAL='final'))
        scope = {'VERSION': '0.3.0-rc.1', 'mobase': mobase}
        exec(compile(ast.Module(body=[version], type_ignores=[]), str(source), 'exec'), scope)
        self.assertIs(scope['version'](None), constructor.return_value)
        constructor.assert_called_once_with(0, 3, 0, 0, 'final')
        constructor.return_value.parse.assert_called_once_with('0.3.0rc1')
