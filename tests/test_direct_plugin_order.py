"""Direct plugin order checks use MO2's effective core-files preference."""
import sys
import types
import unittest
from unittest.mock import Mock, patch

import test_bridge
from mo2_codex_bridge import mo2_settings


class DirectPluginOrderTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def add_primaries(self):
        pl = self.organizer.pl
        pl.order[:] = ['Master.esm', 'Core.esm', 'Optional.esm', 'Child.esp']
        pl.active.add('Core.esm')
        pl.refresh_indexes()
        pl.write_files()
        game = self.organizer.managedGame()
        game.primaryPlugins = lambda: ['MASTER.ESM', 'Uninstalled.esm', 'Core.esm']
        self.organizer.managedGame = lambda: game
        return pl

    def test_forced_core_order_failure_is_definite_with_no_native_setters(self):
        pl = self.add_primaries()
        before = self.ops.snapshot()
        files = [self.root / 'profile' / filename for filename in ('loadorder.txt', 'plugins.txt')]
        saved = [path.read_bytes() for path in files]
        with patch('mo2_codex_bridge.operations.core_prefix_required', return_value=True), \
                patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(ValueError, 'primary plugin prefix.*Master.esm, Core.esm') as blocked:
                self.change('set_plugin_order', plugins=['Master.esm', 'Optional.esm', 'Core.esm', 'Child.esp'])
            setter.assert_not_called()
        self.assertFalse(blocked.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual([path.read_bytes() for path in files], saved)

    def test_forced_core_allows_canonical_prefix_without_uninstalled_primary(self):
        pl = self.add_primaries()
        with patch('mo2_codex_bridge.operations.core_prefix_required', return_value=True):
            self.assertTrue(self.change('set_plugin_order', plugins=list(pl.order))['persisted'])

    def test_setting_disabled_allows_the_same_order(self):
        self.add_primaries()
        order = ['Master.esm', 'Optional.esm', 'Core.esm', 'Child.esp']
        with patch('mo2_codex_bridge.operations.core_prefix_required', return_value=False):
            self.assertEqual(self.change('set_plugin_order', plugins=order)['actual'], order)

    def test_force_core_setting_is_checked_after_native_save_wait(self):
        pl = self.add_primaries()
        (self.root / 'profile/loadorder.txt').write_text('Master.esm\n', encoding='utf-8')
        forced = False

        def wait(predicate, timeout):
            nonlocal forced
            self.assertFalse(predicate())
            pl.write_files()
            forced = True
            return predicate()

        self.ops.wait_until = wait
        with patch('mo2_codex_bridge.operations.core_prefix_required', side_effect=lambda: forced), \
                patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(ValueError, 'primary plugin prefix'):
                self.change('set_plugin_order', plugins=['Master.esm', 'Optional.esm', 'Core.esm', 'Child.esp'])
            setter.assert_not_called()
        self.assertTrue(forced)

    def test_qsettings_uses_active_instance_and_treats_unknown_as_forced(self):
        directory = self.root / 'active-instance'
        directory.mkdir()
        ini = directory / 'ModOrganizer.ini'
        ini.write_text('[Settings]\nforce_enable_core_files=false\n', encoding='utf-8')
        settings = Mock()
        qt = types.SimpleNamespace(QSettings=Mock(return_value=settings))
        qt.QSettings.Format.IniFormat = object()
        qt.QSettings.Status.NoError = object()
        settings.status.return_value = qt.QSettings.Status.NoError
        with patch.dict(sys.modules, {'PyQt6.QtCore': qt}), \
                patch.object(mo2_settings, 'instance_directory', return_value=str(directory)):
            for value, expected in ((False, False), ('false', False), (True, True), (None, True), ('broken', True)):
                with self.subTest(value=value):
                    settings.value.return_value = value
                    self.assertIs(mo2_settings.core_prefix_required(), expected)
            qt.QSettings.assert_called_with(ini.as_posix(), qt.QSettings.Format.IniFormat)
            settings.value.assert_called_with('Settings/force_enable_core_files', True)
            settings.sync.assert_not_called()
            settings.setValue.assert_not_called()
            settings.status.return_value = object()
            settings.value.return_value = False
            self.assertTrue(mo2_settings.core_prefix_required())
