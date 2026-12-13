"""Archive verification keeps its GUI ownership and connection guards."""
import ast
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


class Signal:
    def __init__(self):
        self.slots = []

    def connect(self, slot):
        self.slots.append(slot)

    def emit(self, value):
        for slot in self.slots:
            slot(value)


class FixtureCheckBox:
    """setChecked emits toggled on change. A user click also emits clicked."""
    def __init__(self):
        self.checked = False
        self.enabled = True
        self.clicked = Signal()
        self.toggled = Signal()

    def setToolTip(self, text):
        self.tooltip = text

    def setChecked(self, checked):
        if self.checked != checked:
            self.checked = checked
            self.toggled.emit(checked)

    def setEnabled(self, enabled):
        self.enabled = enabled

    def click(self):
        if self.enabled:
            self.setChecked(not self.checked)
            self.clicked.emit(self.checked)


class ArchiveBridgeLifecycleTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((ROOT / "mo2_codex_bridge/plugin.py").read_text(encoding="utf-8"))
        plugin = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "BridgePlugin")
        selected = {"settings", "display", "before_native_write", "connection_allows_write", "archive_installer", "stop"}
        methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in selected]
        fixture_class = ast.ClassDef(name="TestPlugin", bases=[], keywords=[], body=methods, decorator_list=[])
        fixture = ast.fix_missing_locations(ast.Module(body=[fixture_class], type_ignores=[]))
        self.modal = Mock(return_value=None)
        self.checkbox = FixtureCheckBox()
        self.removal_checkbox = FixtureCheckBox()
        checkboxes = {'Allow changes to mods and configuration': self.checkbox,
                      'Allow permanent mod removal': self.removal_checkbox}
        namespace = {"ExitStack": ExitStack, "contextmanager": contextmanager,
                     "QApplication": SimpleNamespace(activeModalWidget=self.modal),
                     "QDialog": Mock(), "QVBoxLayout": Mock(), "QLabel": Mock(),
                     "QPushButton": Mock(), "QCheckBox": checkboxes.__getitem__,
                     "mobase": SimpleNamespace(PluginSetting=lambda key, description, default: (key, default))}
        exec(compile(fixture, "<archive bridge lifecycle fixture>", "exec"), namespace)
        self.owner = namespace["TestPlugin"]()
        self.owner.archive_native_active = False
        self.owner.stopping = False
        self.owner.disable_epoch = 0
        self.owner.owner_error = None
        self.owner.dialog = None
        self.owner.isActive = Mock(return_value=True)
        self.owner.name = lambda: "Fixture bridge"
        self.owner.organizer = SimpleNamespace(pluginSetting=Mock(return_value=True), setPluginSetting=Mock())
        self.owner.update_connection_label = Mock()
        self.owner._parentWidget = Mock()

    def test_revoked_permission_or_unrelated_modal_prevents_native_handoff(self):
        self.owner.before_native_write()
        self.owner.organizer.pluginSetting.return_value = False
        with self.assertRaisesRegex(RuntimeError, "disabled in MO2"):
            with self.owner.archive_installer():
                self.fail("Installer ownership activated after write permission was revoked")
        self.assertFalse(self.owner.archive_native_active)
        self.owner.organizer.pluginSetting.return_value = True
        self.modal.return_value = object()
        with self.assertRaisesRegex(RuntimeError, "Close the current MO2 dialog"):
            self.owner.before_native_write()
        self.owner.isActive.return_value = False
        with self.assertRaisesRegex(RuntimeError, "connection stopped"):
            self.owner.before_native_write()

    def test_write_checkbox_reflects_only_explicit_permission_and_keeps_default(self):
        self.assertIs(dict(self.owner.settings())["allow_changes"], False)
        self.assertIs(dict(self.owner.settings())["allow_permanent_removal"], False)
        for value in (True, False, None, 0, 1, "false", "true", [], {}):
            with self.subTest(value=value):
                self.owner.organizer.pluginSetting.return_value = value
                self.owner.display()
                self.assertIs(self.checkbox.checked, value is True)
                self.assertIs(self.removal_checkbox.checked, value is True)
                self.assertIs(self.removal_checkbox.enabled, value is True)
        self.owner.organizer.setPluginSetting.assert_not_called()

    def test_removal_checkbox_changes_its_own_setting_only(self):
        self.owner.organizer.pluginSetting.side_effect = lambda name, key: key == 'allow_changes'
        self.owner.display()
        self.assertTrue(self.checkbox.checked)
        self.assertFalse(self.removal_checkbox.checked)
        self.removal_checkbox.click()
        self.owner.organizer.setPluginSetting.assert_called_once_with("Fixture bridge", "allow_permanent_removal", True)

    def test_removal_preference_survives_disabling_changes_toggling_and_reopening(self):
        settings = {'allow_changes': False, 'allow_permanent_removal': True}
        self.owner.organizer.pluginSetting.side_effect = lambda name, key: settings[key]
        self.owner.organizer.setPluginSetting.side_effect = lambda name, key, value: settings.update({key: value})
        for preference in (True, False):
            with self.subTest(preference=preference):
                settings.update(allow_changes=False, allow_permanent_removal=preference)
                self.owner.organizer.setPluginSetting.reset_mock()
                self.owner.display()
                self.assertFalse(self.checkbox.checked)
                self.assertFalse(self.removal_checkbox.enabled)
                self.assertIs(self.removal_checkbox.checked, preference)
                self.removal_checkbox.click()
                self.owner.organizer.setPluginSetting.assert_not_called()
                for general in (True, False, True):
                    self.checkbox.click()
                    self.assertIs(self.removal_checkbox.enabled, general)
                    self.assertIs(self.removal_checkbox.checked, preference)
                    self.assertEqual(settings, {'allow_changes': general, 'allow_permanent_removal': preference})
                self.owner.dialog.close()
                self.owner.display()
                self.assertTrue(self.removal_checkbox.enabled)
                self.assertIs(self.removal_checkbox.checked, preference)
                self.assertEqual(self.owner.organizer.setPluginSetting.call_count, 3)

    def test_reopening_reads_changes_made_in_native_settings_without_writing(self):
        settings = {'allow_changes': True, 'allow_permanent_removal': True}
        self.owner.organizer.pluginSetting.side_effect = lambda name, key: settings[key]
        self.owner.display()
        self.assertTrue(self.removal_checkbox.enabled)
        self.owner.dialog.close()
        settings.update(allow_changes=False, allow_permanent_removal=False)
        self.owner.display()
        self.assertFalse(self.checkbox.checked)
        self.assertFalse(self.removal_checkbox.checked)
        self.assertFalse(self.removal_checkbox.enabled)
        self.owner.organizer.setPluginSetting.assert_not_called()

    def test_visual_checkbox_toggle_is_not_permission_and_reopens_from_saved_state(self):
        self.owner.organizer.pluginSetting.return_value = False
        self.owner.display()
        self.checkbox.setChecked(True)
        self.assertTrue(self.checkbox.checked)
        self.assertFalse(self.removal_checkbox.enabled)
        with self.assertRaisesRegex(RuntimeError, 'disabled in MO2'):
            self.owner.before_native_write()
        self.owner.display()
        self.assertFalse(self.checkbox.checked)
        self.owner.organizer.setPluginSetting.assert_not_called()
        self.checkbox.click()
        self.owner.organizer.setPluginSetting.assert_called_once_with('Fixture bridge', 'allow_changes', True)

    def test_denied_owner_cannot_toggle_shared_write_settings(self):
        self.owner.owner_error = "Another MO2 process owns this bridge data directory"
        self.owner.display()
        self.assertFalse(self.checkbox.enabled)
        self.assertFalse(self.removal_checkbox.enabled)
        self.checkbox.click()
        self.removal_checkbox.click()
        self.owner.organizer.setPluginSetting.assert_not_called()

    def test_unknown_permission_during_native_handoff_refuses_before_mutation(self):
        for value in (None, 0, 1, "false", "true", [], {}):
            self.owner.organizer.pluginSetting.return_value = value
            with self.subTest(value=value), self.assertRaisesRegex(RuntimeError, "disabled in MO2"):
                with self.owner.archive_installer():
                    self.fail("Installer ownership activated without explicit permission")
            self.assertFalse(self.owner.archive_native_active)

    def test_native_scope_releases_old_dialog_controls_on_failure(self):
        with self.assertRaisesRegex(RuntimeError, "fixture install failure"):
            with self.owner.archive_installer():
                self.assertTrue(self.owner.archive_native_active)
                self.owner.installer_dialog = object()
                self.owner.installer_controls = {"fixture": object()}
                raise RuntimeError("fixture install failure")
        self.assertFalse(self.owner.archive_native_active)
        self.assertIsNone(self.owner.installer_dialog)
        self.assertEqual(self.owner.installer_controls, {})

    def test_shutdown_closes_hash_worker_and_refuses_late_handoff(self):
        with TemporaryDirectory() as directory:
            self.owner.data = Path(directory)
            self.owner.server = None
            self.owner.connection_resources = None
            verifier = SimpleNamespace(close=Mock())
            self.owner.ops = SimpleNamespace(archive_verifier=verifier, nexus=None)
            self.owner.stop()
            verifier.close.assert_called_once_with()
        self.assertTrue(self.owner.stopping)
        with self.assertRaisesRegex(RuntimeError, "connection stopped"):
            with self.owner.archive_installer():
                self.fail("Installer activated during shutdown")


if __name__ == "__main__":
    unittest.main()
