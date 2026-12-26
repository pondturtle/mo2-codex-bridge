"""Installer signal and stale-dialog regressions using isolated Qt contract doubles."""
from enum import IntFlag
import importlib.util
from pathlib import Path
import sys
import types
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


class Widget:
    def __init__(self, name='', text=''):
        self._name, self._text, self.visible, self.enabled = name, text, True, True
        self.deleted = False
        self.parent = None
    def parentWidget(self): return self.parent
    def window(self): return self.parent.window() if self.parent else self
    def objectName(self): return self._name
    def text(self): return self._text
    def isVisible(self): return self.visible
    def isEnabled(self): return self.enabled


class Group:
    def __init__(self, exclusive=True): self.value, self.members = exclusive, []
    def exclusive(self): return self.value


class Button(Widget):
    def __init__(self, name='', text='', checked=False, checkable=False, exclusive=False, group=None):
        super().__init__(name, text)
        self.checked, self.checkable, self.exclusive, self._group = checked, checkable, exclusive, group
        self.clicks, self.sets, self.on_click = 0, 0, lambda: None
        if group is not None: group.members.append(self)
    def isCheckable(self): return self.checkable
    def isChecked(self): return self.checked
    def autoExclusive(self): return self.exclusive
    def group(self): return self._group
    def setChecked(self, value): self.sets += 1; self.checked = value
    def click(self):
        if not self.enabled: return
        self.clicks += 1
        if self.checkable:
            exclusive = self._group.exclusive() if self._group else self.exclusive
            if not self.checked or not exclusive:
                self.checked = not self.checked
                if self.checked and self._group and self._group.exclusive():
                    for other in self._group.members:
                        if other is not self: other.checked = False
        self.on_click()


class Choice(Button):
    def __init__(self, name='choice', text='', **kwargs):
        super().__init__(name, text, checkable=True, **kwargs)


class Radio(Choice):
    def __init__(self, name='choice', text='', **kwargs):
        super().__init__(name, text, exclusive=True, **kwargs)


class Combo(Widget):
    def __init__(self, name='choice', values=('A', 'B')):
        super().__init__(name)
        self.values, self.index = values, 0
    def currentText(self): return self.values[self.index]
    def currentIndex(self): return self.index
    def count(self): return len(self.values)
    def itemText(self, index): return self.values[index]
    def setCurrentIndex(self, index): self.index = index


class Line(Widget):
    class EchoMode: Normal = 0
    def echoMode(self): return 0
    def isReadOnly(self): return False


class Label(Widget): pass


class Box(Widget):
    def title(self): return self._text


class Stack(Widget):
    def __init__(self, parent):
        super().__init__('stepsStack')
        self.parent, self.page, self.index = parent, Box(text='Step 1'), 0
        self.page.parent = self
    def currentWidget(self): return self.page
    def currentIndex(self): return self.index


class Dialog(Widget):
    class DialogCode(IntFlag):
        Rejected = 0
        Accepted = 1
    def __init__(self, name='FomodInstallerDialog', title='Test installer'):
        super().__init__(name)
        self.title, self.children = title, []
        self.native_class = None
        self.code = 0

    def metaObject(self): return types.SimpleNamespace(className=lambda: self.native_class or self._name)
    def result(self): return self.code
    def finish(self):
        self.code, self.visible, Application.dialog = 1, False, None

    def populate(self, children):
        self.children = children
        names = {w.objectName() for w in children}
        roles = ['manualBtn', 'cancelBtn']
        if self._name == 'FomodInstallerDialog':
            roles += ['prevBtn', 'nextBtn']
            self.stack = Stack(self)
            self.group = Box(text='Options')
            self.group.parent = self.stack.page
            self.children.append(self.stack)
        else:
            roles.append('okBtn')
        if 'nameCombo' not in names:
            self.children.append(Combo('nameCombo', ('fixture AI MADE', 'Neighbor')))
        self.children.extend(Button(name) for name in roles if name not in names)
        for widget in self.children:
            widget.parent = self.group if isinstance(widget, Choice) else self

    def windowTitle(self): return self.title
    def findChildren(self, kind): return [w for w in self.children if isinstance(w, kind)]
    def findChild(self, kind, name): return next((w for w in self.children if isinstance(w, kind) and w.objectName() == name), None)


class MessageBox(Dialog):
    class StandardButton(IntFlag):
        NoButton = 0
        Ok = 1
        Cancel = 2
        Yes = 4
        No = 8

    def standardButtons(self):
        return self.StandardButton.Ok | self.StandardButton.Cancel


class Application:
    dialog = None
    @classmethod
    def activeModalWidget(cls): return cls.dialog


fakeqt = types.ModuleType('PyQt6')
fakeqt.sip = types.SimpleNamespace(unwrapinstance=lambda w: id(w), isdeleted=lambda w: w.deleted)
widgets = types.ModuleType('PyQt6.QtWidgets')
for name, value in {'QAbstractButton': Button, 'QApplication': Application, 'QComboBox': Combo, 'QDialog': Dialog,
                    'QLabel': Label, 'QLineEdit': Line, 'QMessageBox': MessageBox,
                    'QCheckBox': Choice, 'QRadioButton': Radio, 'QPushButton': Button,
                    'QGroupBox': Box, 'QStackedWidget': Stack}.items(): setattr(widgets, name, value)
with patch.dict(sys.modules, {'PyQt6': fakeqt, 'PyQt6.QtWidgets': widgets}):
    spec = importlib.util.spec_from_file_location('mo2_codex_bridge.dialogs_contract_under_test', ROOT / 'mo2_codex_bridge/dialogs.py')
    dialogs = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(dialogs)


class InstallerChoiceTests(unittest.TestCase):
    def setUp(self):
        self.profile, self.allow = 'Test Profile', True
        self.owner = types.SimpleNamespace(busy=True, archive_native_active=True, active_job={'job_id': 'fixtureinstall', 'action': 'install_archive',
            'params': {'expected_profile': 'Test Profile', 'name': 'fixture AI MADE'}}, name=lambda: 'bridge',
            connection_allows_write=lambda: True, ops=types.SimpleNamespace(running=set(), check_game=lambda: None), organizer=types.SimpleNamespace(
                profileName=lambda: self.profile, pluginSetting=lambda *_: self.allow))
        self.dialog = Dialog()
        Application.dialog = self.dialog
    def tearDown(self): Application.dialog = None
    def request(self, control, **extra):
        current = dialogs.state(self.owner)
        return dict(dialog_id=current['dialog_id'], dialog_revision=current['dialog_revision'], control_id=str(id(control)), **extra)
    def test_checkbox_emits_native_clicked_and_updates_next_button(self):
        choice, next_button = Choice(), Button('nextBtn')
        next_button.enabled = False
        choice.on_click = lambda: setattr(next_button, 'enabled', choice.checked)
        self.dialog.populate([choice, next_button])
        result = dialogs.choose(self.owner, self.request(choice, checked=True))
        self.assertTrue(choice.checked)
        self.assertTrue(next_button.enabled)
        self.assertEqual((choice.clicks, choice.sets), (1, 0))
        self.assertTrue(result['installer_state']['installer_open'])
    def test_checkbox_deselect_uses_click_and_updates_native_state(self):
        choice = Choice(checked=True)
        self.dialog.populate([choice])
        dialogs.choose(self.owner, self.request(choice, checked=False))
        self.assertFalse(choice.checked)
        self.assertEqual(choice.clicks, 1)
    def test_same_selection_is_idempotent(self):
        choice = Choice(checked=True)
        self.dialog.populate([choice])
        result = dialogs.choose(self.owner, self.request(choice, checked=True))
        self.assertFalse(result['changed'])
        self.assertEqual(choice.clicks, 0)
    def test_radio_selection_preserves_native_exclusivity(self):
        group = Group()
        a, b = Choice(checked=True, group=group), Choice(group=group)
        self.dialog.populate([a, b])
        dialogs.choose(self.owner, self.request(b, checked=True))
        self.assertEqual((a.checked, b.checked), (False, True))
        self.assertEqual(b.clicks, 1)
    def test_selected_exclusive_radio_cannot_be_unchecked_directly(self):
        a = Choice(checked=True, exclusive=True)
        self.dialog.populate([a])
        with self.assertRaisesRegex(ValueError, 'exclusive choice'):
            dialogs.choose(self.owner, self.request(a, checked=False))
        self.assertTrue(a.checked)
        self.assertEqual(a.clicks, 0)
    def test_nonexclusive_button_group_allows_unchecking(self):
        group = Group(False)
        a = Choice(checked=True, exclusive=True, group=group)
        self.dialog.populate([a])
        dialogs.choose(self.owner, self.request(a, checked=False))
        self.assertFalse(a.checked)
    def test_quick_install_leaves_owned_dialog_open_when_writes_revoked(self):
        self.dialog._name = 'SimpleInstallDialog'
        name = Combo('nameCombo', ('fixture AI MADE',))
        ok = Button('okBtn')
        self.dialog.populate([name, ok])
        self.allow = False
        dialogs.accept_quick_install(self.owner)
        self.assertEqual(ok.clicks, 0)
        self.assertIs(Application.dialog, self.dialog)

    def test_quick_install_rechecks_revocation_at_final_authorization(self):
        self.dialog._name = 'SimpleInstallDialog'
        name = Combo('nameCombo', ('fixture AI MADE',))
        ok = Button('okBtn')
        self.dialog.populate([name, ok])
        original, reads = dialogs.state, []

        def revoke_on_last_check(owner):
            reads.append(True)
            if len(reads) == 3:
                self.allow = False
            return original(owner)

        with patch.object(dialogs, 'state', revoke_on_last_check):
            dialogs.accept_quick_install(self.owner)
        self.assertEqual(len(reads), 3)
        self.assertEqual(ok.clicks, 0)
        self.assertIs(Application.dialog, self.dialog)

    def test_closed_connection_prevents_explicit_installer_control(self):
        ok = Choice()
        self.dialog.populate([ok])
        self.owner.connection_allows_write = lambda: False
        with self.assertRaisesRegex(ValueError, 'connection is disabled') as caught:
            dialogs.choose(self.owner, self.request(ok, checked=True))
        self.assertIs(caught.exception.bridge_failure["changes_may_have_occurred"], False)
        self.assertEqual(ok.clicks, 0)

    def test_stale_revision_stops_before_click(self):
        a = Choice()
        self.dialog.populate([a])
        params = self.request(a, checked=True)
        a._text = 'changed option'
        with self.assertRaisesRegex(ValueError, 'Installer changed'):
            dialogs.choose(self.owner, params)
        self.assertEqual(a.clicks, 0)
    def test_last_moment_revision_change_stops_before_click(self):
        a = Choice()
        self.dialog.populate([a])
        params = self.request(a, checked=True)
        real, calls = dialogs.state, []
        def changed(owner):
            calls.append(True)
            if len(calls) == 2: a._text = 'changed during validation'
            return real(owner)
        with patch.object(dialogs, 'state', changed), self.assertRaisesRegex(ValueError, 'Installer changed'):
            dialogs.choose(self.owner, params)
        self.assertEqual(a.clicks, 0)
    def test_active_job_replacement_invalidates_revision(self):
        a = Choice()
        self.dialog.populate([a])
        params = self.request(a, checked=True)
        self.owner.active_job = dict(self.owner.active_job, job_id='newinstall')
        with self.assertRaisesRegex(ValueError, 'Installer changed'):
            dialogs.choose(self.owner, params)
        self.assertEqual(a.clicks, 0)
    def test_group_membership_revision_change_stops_click(self):
        a = Choice(group=Group())
        self.dialog.populate([a])
        params = self.request(a, checked=True)
        a._group = Group()
        with self.assertRaisesRegex(ValueError, 'Installer changed'):
            dialogs.choose(self.owner, params)
        self.assertEqual(a.clicks, 0)
    def test_profile_permissions_and_running_tools_stop_click(self):
        for field, value in [('profile', 'Original Profile'), ('allow', False), ('running', {'SkyrimSE.exe'})]:
            self.setUp()
            a = Choice()
            self.dialog.populate([a])
            params = self.request(a, checked=True)
            if field == 'running': self.owner.ops.running = value
            else: setattr(self, field, value)
            with self.subTest(field=field), self.assertRaises(ValueError):
                dialogs.choose(self.owner, params)
            self.assertEqual(a.clicks, 0)
    def test_refused_native_selection_is_not_reported_success(self):
        a = Choice()
        self.dialog.populate([a])
        a.on_click = lambda: setattr(a, 'checked', False)
        with self.assertRaisesRegex(RuntimeError, 'did not retain'):
            dialogs.choose(self.owner, self.request(a, checked=True))
    def test_push_button_executes_guarded_click_before_success(self):
        a = Button('nextBtn')
        self.dialog.populate([a])
        result = dialogs.choose(self.owner, self.request(a))
        self.assertEqual(a.clicks, 1)
        self.assertEqual(result['action'], 'clicked')
    def test_deleted_or_disabled_control_is_refused(self):
        for field in ('deleted', 'enabled'):
            a = Choice()
            self.dialog.populate([a])
            params = self.request(a, checked=True)
            setattr(a, field, field == 'deleted')
            with self.subTest(field=field), self.assertRaises(ValueError):
                dialogs.choose(self.owner, params)
            self.assertEqual(a.clicks, 0)
    def test_matching_but_unowned_installer_during_archive_wait_is_inaccessible(self):
        self.dialog._name = 'SimpleInstallDialog'
        self.dialog.populate([Combo('nameCombo', ('fixture AI MADE',)), Button('okBtn')])
        previous_request = self.request(self.dialog.children[1])
        self.owner.archive_native_active = False
        self.assertFalse(dialogs.state(self.owner)['installer_open'])
        dialogs.accept_quick_install(self.owner)
        with self.assertRaisesRegex(ValueError, 'Installer changed'):
            dialogs.choose(self.owner, previous_request)
        self.assertEqual(self.dialog.children[1].clicks, 0)

    def test_quick_install_name_remains_fixed(self):
        self.dialog._name = 'SimpleInstallDialog'
        combo = Combo('nameCombo', ('fixture AI MADE', 'unexpected'))
        button = Button('okBtn')
        self.dialog.populate([combo, button])
        dialogs.accept_quick_install(self.owner)
        self.assertEqual(button.clicks, 1)
        combo.index = 1
        dialogs.accept_quick_install(self.owner)
        self.assertEqual(button.clicks, 1)
        with self.assertRaisesRegex(ValueError, 'target name is fixed'):
            dialogs.choose(self.owner, self.request(combo, index=0))

    def test_unknown_permission_blocks_manual_and_automatic_installer_inputs(self):
        self.dialog._name = 'SimpleInstallDialog'
        name, ok = Combo('nameCombo', ('fixture AI MADE',)), Button('okBtn')
        self.dialog.populate([name, ok])
        for setting in (False, None, 0, 1, 'false', 'true', [], {}):
            with self.subTest(setting=setting):
                self.allow = setting
                self.assertTrue(dialogs.state(self.owner)['installer_open'])
                with self.assertRaisesRegex(ValueError, 'Changes are disabled') as refused:
                    dialogs.choose(self.owner, self.request(ok))
                self.assertIs(refused.exception.bridge_failure['changes_may_have_occurred'], False)
                dialogs.accept_quick_install(self.owner)
        self.assertEqual(ok.clicks, 0)
        self.allow = True
        dialogs.accept_quick_install(self.owner)
        self.assertEqual(ok.clicks, 1)

    def test_installer_permission_is_checked_again_immediately_before_click(self):
        self.dialog._name = 'SimpleInstallDialog'
        name, ok = Combo('nameCombo', ('fixture AI MADE',)), Button('okBtn')
        self.dialog.populate([name, ok])
        for automatic in (False, True):
            with self.subTest(automatic=automatic):
                permissions = iter((True, None))
                self.owner.organizer.pluginSetting = lambda _, key: next(permissions) if key == 'allow_changes' else True
                if automatic:
                    dialogs.accept_quick_install(self.owner)
                else:
                    with self.assertRaisesRegex(ValueError, 'Changes are disabled'):
                        dialogs.choose(self.owner, self.request(ok))
                self.assertEqual(ok.clicks, 0)
    def test_regular_combo_validates_and_verifies_index(self):
        # No editable generic combo exists in either supported installer.
        combo = Combo()
        self.dialog.populate([])
        previous = self.request(combo)
        self.dialog.children.append(combo)
        for bad in (True, -1, 2, None, 1):
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, 'Installer changed'):
                dialogs.choose(self.owner, dict(previous, index=bad))
        self.assertEqual(combo.index, 0)
    def test_inapplicable_selection_fields_refused_before_action(self):
        checkbox = Choice()
        combo = Combo('nameCombo')
        self.dialog.populate([checkbox, combo])
        with self.assertRaisesRegex(ValueError, 'do not accept'):
            dialogs.choose(self.owner, self.request(checkbox, checked=True, index=1))
        with self.assertRaisesRegex(ValueError, 'do not accept'):
            dialogs.choose(self.owner, self.request(combo, index=1, checked=True))
        self.assertEqual(checkbox.clicks, 0)
        self.assertEqual(combo.index, 0)

    def test_unrelated_modal_is_not_controllable(self):
        self.dialog._name, self.dialog.title = 'Settings', 'Settings'
        a = Button('delete')
        self.dialog.populate([a])
        self.assertFalse(dialogs.state(self.owner)['installer_open'])

    def test_unknown_modal_has_bounded_diagnostic_and_no_control_challenge(self):
        original_control = Button('nextBtn')
        self.dialog.populate([original_control])
        previous = self.request(original_control)
        unknown = MessageBox('SimpleInstallDialog', 'Mod Installation with untrusted title')
        ok = Button('okBtn', text='untrusted button label')
        unknown.children = [Combo('nameCombo', ('fixture AI MADE',)), ok, Label(text='sensitive prompt text')]
        Application.dialog = unknown
        summary = dialogs.state(self.owner)
        self.assertEqual(summary, {
            'installer_open': False, 'user_action_required': True, 'install_job_id': 'fixtureinstall',
            'modal_kind': 'message_box', 'standard_buttons': ['Ok', 'Cancel'],
            'message': 'MO2 is waiting for manual action in an unsupported dialog. Inspect it in MO2.',
        })
        self.assertEqual(self.owner.installer_controls, {})
        dialogs.accept_quick_install(self.owner)
        with self.assertRaisesRegex(ValueError, 'Installer changed') as caught:
            dialogs.choose(self.owner, previous)
        self.assertEqual(caught.exception.bridge_failure,
                         {'changes_may_have_occurred': False, 'error_code': 'installer_changed'})
        self.assertEqual((ok.clicks, original_control.clicks), (0, 0))

    def test_modal_details_remain_private_outside_native_archive_install(self):
        self.owner.archive_native_active = False
        with patch.object(Application, 'activeModalWidget', side_effect=AssertionError('unexpected UI read')):
            result = dialogs.state(self.owner)
        self.assertEqual(result, {'installer_open': False, 'message': 'No supported installer dialog is active'})

    def test_transient_deleted_qt_control_cannot_escape_automatic_timer(self):
        self.dialog._name = 'SimpleInstallDialog'
        name, ok = Combo('nameCombo', ('fixture AI MADE',)), Button('okBtn')
        self.dialog.populate([name, ok])
        with patch.object(ok, 'isVisible', side_effect=RuntimeError('wrapped Qt control was deleted')):
            dialogs.accept_quick_install(self.owner)
        self.assertEqual(ok.clicks, 0)


if __name__ == '__main__':
    unittest.main()
