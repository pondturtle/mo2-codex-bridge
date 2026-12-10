"""Archive verification keeps its GUI ownership and connection guards."""
import ast
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


class ArchiveBridgeLifecycleTests(unittest.TestCase):
    def setUp(self):
        source = ast.parse((ROOT / "mo2_codex_bridge/plugin.py").read_text(encoding="utf-8"))
        plugin = next(node for node in source.body if isinstance(node, ast.ClassDef) and node.name == "BridgePlugin")
        selected = {"settings", "display", "before_native_write", "archive_installer", "stop"}
        methods = [node for node in plugin.body if isinstance(node, ast.FunctionDef) and node.name in selected]
        fixture_class = ast.ClassDef(name="TestPlugin", bases=[], keywords=[], body=methods, decorator_list=[])
        fixture = ast.fix_missing_locations(ast.Module(body=[fixture_class], type_ignores=[]))
        self.modal = Mock(return_value=None)
        self.checkbox = Mock()
        self.removal_checkbox = Mock()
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
        self.owner.owner_error = None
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
        self.assertIs(dict(self.owner.settings())["allow_changes"], True)
        self.assertIs(dict(self.owner.settings())["allow_permanent_removal"], False)
        for value in (True, False, None, 0, 1, "false", "true", [], {}):
            with self.subTest(value=value):
                self.owner.dialog = None
                self.owner.organizer.pluginSetting.return_value = value
                self.owner.display()
                self.assertIs(self.checkbox.setChecked.call_args.args[0], value is True)
                self.assertIs(self.removal_checkbox.setChecked.call_args.args[0], value is True)
        callback = self.checkbox.toggled.connect.call_args.args[0]
        callback(False)
        self.owner.organizer.setPluginSetting.assert_called_once_with("Fixture bridge", "allow_changes", False)

    def test_removal_checkbox_changes_its_own_setting_only(self):
        self.owner.dialog = None
        self.owner.organizer.pluginSetting.side_effect = lambda name, key: key == 'allow_changes'
        self.owner.display()
        self.checkbox.setChecked.assert_called_once_with(True)
        self.removal_checkbox.setChecked.assert_called_once_with(False)
        self.removal_checkbox.toggled.connect.call_args.args[0](True)
        self.owner.organizer.setPluginSetting.assert_called_once_with("Fixture bridge", "allow_permanent_removal", True)

    def test_denied_owner_cannot_toggle_shared_write_settings(self):
        self.owner.owner_error = "Another MO2 process owns this bridge data directory"
        self.owner.dialog = None
        self.owner.display()
        self.checkbox.setEnabled.assert_called_once_with(False)
        self.removal_checkbox.setEnabled.assert_called_once_with(False)
        self.checkbox.toggled.connect.assert_not_called()
        self.removal_checkbox.toggled.connect.assert_not_called()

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
