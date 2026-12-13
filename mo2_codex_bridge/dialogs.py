"""Controls scoped exclusively to the native installer opened by a bridge job."""
import json
from PyQt6 import sip

from PyQt6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QDialog,
                             QLabel, QLineEdit, QMessageBox)

from .common import digest


class _InstallerPreflightRefusal(ValueError):
    """An installer choice stopped before MO2 processed any input."""

    bridge_failure = {"changes_may_have_occurred": False}

    def __init__(self, message, install_job_id=None):
        super().__init__(message)
        if install_job_id:
            # Only the rejected choice is known to have had no effect.
            self.bridge_failure = {
                **self.bridge_failure, 'install_job_id': install_job_id,
                'next_read_only_check': {'tool': 'mo2_job', 'params': {'job_id': install_job_id}},
            }


class _InstallerStateChanged(_InstallerPreflightRefusal):
    bridge_failure = {**_InstallerPreflightRefusal.bridge_failure, "error_code": "installer_changed"}


class _InstallerDestinationUnverified(_InstallerPreflightRefusal):
    bridge_failure = {**_InstallerPreflightRefusal.bridge_failure, "error_code": "installer_destination_unverified"}


def _native_archive_job(owner):
    active = getattr(owner, 'active_job', None)
    if (owner.busy and getattr(owner, 'archive_native_active', False)
            and active and active['action'] in {'install_archive', 'update_archive'}):
        return active


def _supported_installer(dialog):
    # A tool may not interact with unrelated MO2 settings, authentication or file pickers.
    if not isinstance(dialog, QDialog) or isinstance(dialog, QMessageBox) or sip.isdeleted(dialog):
        return False
    identity = (dialog.objectName() + ' ' + dialog.windowTitle()).lower()
    return any(term in identity for term in ('simpleinstalldialog', 'fomodinstallerdialog', 'fomoddialog', 'manualinstalldialog', 'mod installation'))


def installer_widget(owner):
    if _native_archive_job(owner) is not None:
        dialog = QApplication.activeModalWidget()
        if _supported_installer(dialog):
            return dialog


def state(owner):
    active = _native_archive_job(owner)
    dialog = None if active is None else QApplication.activeModalWidget()
    if not _supported_installer(dialog):
        owner.installer_dialog = None
        owner.installer_controls = {}
        if dialog is None or sip.isdeleted(dialog):
            return {'installer_open': False, 'message': 'No supported installer dialog is active'}
        result = {'installer_open': False, 'user_action_required': True, 'install_job_id': active.get('job_id'),
                  'modal_kind': 'dialog' if isinstance(dialog, QDialog) else 'modal_widget',
                  'message': 'MO2 is waiting for manual action in an unsupported dialog. Inspect it in MO2.'}
        if isinstance(dialog, QMessageBox):
            buttons = dialog.standardButtons()
            result.update(modal_kind='message_box',
                          standard_buttons=[button.name for button in QMessageBox.StandardButton if button and buttons & button])
        return result
    controls = []
    owner.installer_dialog = dialog
    owner.installer_controls = {}
    widgets = dialog.findChildren(QAbstractButton) + dialog.findChildren(QComboBox) + dialog.findChildren(QLineEdit)
    for widget in widgets:
        if not widget.isVisible():
            continue
        item = {'id': str(sip.unwrapinstance(widget)), 'name': widget.objectName(), 'enabled': widget.isEnabled()}
        if isinstance(widget, QAbstractButton):
            item.update(kind='button', text=widget.text(), checkable=widget.isCheckable(), checked=widget.isChecked())
            if widget.isCheckable():
                group = widget.group()
                item.update(exclusive=_exclusive(widget), group_id=str(sip.unwrapinstance(group)) if group is not None else None)
        elif isinstance(widget, QComboBox):
            item.update(kind='choice', value=widget.currentText(), index=widget.currentIndex(),
                        choices=[widget.itemText(i) for i in range(widget.count())])
        elif isinstance(widget, QLineEdit):
            # Installer names are visible; password or hidden fields never appear here.
            if widget.echoMode() != QLineEdit.EchoMode.Normal:
                continue
            item.update(kind='text', value=widget.text(), editable=not widget.isReadOnly())
        controls.append(item)
        owner.installer_controls[item['id']] = widget
    result = {'installer_open': True, 'dialog_id': str(sip.unwrapinstance(dialog)), 'title': dialog.windowTitle(),
              'labels': [w.text() for w in dialog.findChildren(QLabel) if w.isVisible()],
              'controls': controls, 'install_job_id': active.get('job_id')}
    result['dialog_revision'] = digest(json.dumps(result, sort_keys=True).encode())
    return result


def _installer_policy_error(owner):
    if owner.organizer.pluginSetting(owner.name(), 'allow_changes') is not True:
        return 'Changes are disabled in bridge settings'
    if not owner.connection_allows_write():
        return 'The bridge connection is disabled'
    active = getattr(owner, 'active_job', None)
    if not active or owner.organizer.profileName() != active['params'].get('expected_profile'):
        return 'Profile changed while the installer was open'
    if getattr(getattr(owner, 'ops', None), 'running', None):
        return 'Close the game and launched tools before selecting installer options'
    return None


def _authorize(owner, params):
    current = state(owner)
    if (not current['installer_open'] or params.get('dialog_id') != current['dialog_id']
            or params.get('dialog_revision') != current['dialog_revision']):
        raise _InstallerStateChanged('Installer changed. Read installer_state again before selecting an option.')
    error = _installer_policy_error(owner)
    if error is not None:
        raise _InstallerPreflightRefusal(error, current.get('install_job_id'))
    return current


def _exclusive(widget):
    group = widget.group()
    return group.exclusive() if group is not None else widget.autoExclusive()


def _check_quick_destination(owner, job_id):
    # A fresh revision may already show a different name. Re-read the live
    # selection after the final permission check, including for automatic OK.
    dialog = owner.installer_dialog
    active = _native_archive_job(owner)
    expected = active['params'].get('name') if active and active.get('job_id') == job_id else None
    try:
        names = [w for w in dialog.findChildren(QComboBox) if w.objectName() == 'nameCombo']
        if (isinstance(expected, str) and expected and dialog is QApplication.activeModalWidget()
                and len(names) == 1 and not sip.isdeleted(names[0]) and names[0].isVisible()
                and names[0].currentText() == expected):
            return
    except RuntimeError:
        pass  # The Qt control disappeared before confirmation.
    raise _InstallerDestinationUnverified(
        'Cannot confirm the approved Quick Install destination. Check the original job and installer name.', job_id)


def choose(owner, params):
    current = _authorize(owner, params)
    job_id = current.get('install_job_id')
    control_id = params.get('control_id')
    widget = owner.installer_controls.get(control_id) if isinstance(control_id, str) else None
    if widget is None or sip.isdeleted(widget) or not widget.isEnabled() or not widget.isVisible():
        raise _InstallerPreflightRefusal('Installer control is unavailable', job_id)
    if isinstance(widget, QAbstractButton):
        desired = params.get('checked')
        if widget.isCheckable():
            if 'index' in params:
                raise _InstallerPreflightRefusal('Checkable buttons do not accept a choice index', job_id)
            if type(desired) is not bool:
                raise _InstallerPreflightRefusal('A boolean checked value is required', job_id)
            if not desired and widget.isChecked() and _exclusive(widget):
                raise _InstallerPreflightRefusal(
                    'An exclusive choice cannot be unchecked directly; select another option in its group', job_id)
        elif 'checked' in params or 'index' in params:
            raise _InstallerPreflightRefusal('Push buttons do not accept checked or index parameters', job_id)
    elif isinstance(widget, QComboBox):
        if 'checked' in params:
            raise _InstallerPreflightRefusal('Combo choices do not accept a checked value', job_id)
        dialog = installer_widget(owner)
        if dialog.objectName() == 'SimpleInstallDialog':
            raise _InstallerPreflightRefusal('The archive target name is fixed by the install request', job_id)
        index = params.get('index')
        if type(index) is not int or not 0 <= index < widget.count():
            raise _InstallerPreflightRefusal('Invalid choice index', job_id)
    elif isinstance(widget, QLineEdit):
        raise _InstallerPreflightRefusal('Text fields are inspect-only; change archive names in the install request', job_id)
    else:
        raise _InstallerPreflightRefusal('Unsupported installer control', job_id)
    # Re-read the full dialog immediately before the user action. In particular,
    # never queue a later click against a dialog/revision that may have changed.
    _authorize(owner, params)
    if owner.installer_controls.get(params.get('control_id')) is not widget or sip.isdeleted(widget):
        raise _InstallerStateChanged('Installer control changed before selection')
    if (isinstance(widget, QAbstractButton) and widget.objectName() in {'okBtn', 'nextBtn'}
            and owner.installer_dialog.objectName() == 'SimpleInstallDialog'):
        _check_quick_destination(owner, job_id)
    # The policy callback may disable a control after the revision was read.
    # Qt silently ignores click() on disabled buttons.
    if sip.isdeleted(widget) or not widget.isEnabled() or not widget.isVisible():
        raise _InstallerPreflightRefusal('Installer control is unavailable', job_id)
    if isinstance(widget, QAbstractButton):
        if widget.isCheckable():
            changed = widget.isChecked() != desired
            if changed:
                widget.click()  # Emits clicked and respects native/exclusive choice handling.
            if sip.isdeleted(widget) or widget.isChecked() != desired:
                raise RuntimeError('Native installer did not retain the requested selection; inspect installer_state')
            after = state(owner)
            return {'selection_applied': True, 'changed': changed, 'control_id': params['control_id'],
                    'installer_state': after}
        widget.click()
        return {'selection_applied': True, 'control_id': params['control_id'], 'action': 'clicked'}
    widget.setCurrentIndex(index)
    if sip.isdeleted(widget) or widget.currentIndex() != index:
        raise RuntimeError('Native installer did not retain the requested choice; inspect installer_state')
    return {'selection_applied': True, 'control_id': params['control_id'], 'installer_state': state(owner)}


def accept_quick_install(owner):
    try:
        dialog = installer_widget(owner)
        if dialog is None or dialog.objectName() != 'SimpleInstallDialog':
            return
        combo = dialog.findChild(QComboBox, 'nameCombo')
        button = dialog.findChild(QAbstractButton, 'okBtn')
        expected = owner.active_job['params'].get('name')
        if (combo is not None and button is not None and not sip.isdeleted(combo) and not sip.isdeleted(button)
                and combo.currentText() == expected and not button.isCheckable()
                and button.isVisible() and button.isEnabled()):
            current = state(owner)
            if not current['installer_open'] or owner.installer_dialog is not dialog:
                return
            choose(owner, {'dialog_id': current['dialog_id'], 'dialog_revision': current['dialog_revision'],
                           'control_id': str(sip.unwrapinstance(button))})
    except (_InstallerPreflightRefusal, RuntimeError):
        # A stale or deleted Qt control must not escape the automatic timer callback.
        return
