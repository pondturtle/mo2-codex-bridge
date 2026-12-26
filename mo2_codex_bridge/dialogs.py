"""Controls scoped exclusively to the native installer opened by a bridge job."""
import json
from uuid import uuid4

from PyQt6 import sip
from PyQt6.QtWidgets import (QAbstractButton, QApplication, QComboBox, QDialog,
                             QCheckBox, QGroupBox, QLabel, QMessageBox,
                             QPushButton, QRadioButton, QStackedWidget)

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


_QUICK = 'SimpleInstallDialog'
_FOMOD = 'FomodInstallerDialog'
_BUTTONS = {
    _QUICK: ('okBtn', 'manualBtn', 'cancelBtn'),
    _FOMOD: ('prevBtn', 'nextBtn', 'manualBtn', 'cancelBtn'),
}


class _Controls(dict):
    """Hold Qt wrappers until the next observation or archive context exit."""


def _kind(dialog):
    if (isinstance(dialog, QDialog) and not isinstance(dialog, QMessageBox)
            and not sip.isdeleted(dialog) and dialog.isVisible()):
        name = dialog.objectName()
        if name in _BUTTONS and dialog.metaObject().className() == name:
            return name


def _identity(widget):
    return str(sip.unwrapinstance(widget))


def _option_group(widget, page):
    # FOMOD readInstallStep nests the group in a scroll area's frame.
    group = widget.parentWidget()
    if not isinstance(group, QGroupBox) or group is page:
        return None
    ancestor = group
    for _ in range(8):
        ancestor = ancestor.parentWidget()
        if ancestor is page:
            return group
        if ancestor is None or isinstance(ancestor, QGroupBox):
            break


def _inspect(dialog, kind, active):
    # Do not infer roles from localized text. Only these native dialogs and
    # their direct navigation buttons have a known destination contract.
    combos = dialog.findChildren(QComboBox)
    if len(combos) != 1:
        return
    target = combos[0]
    if (sip.isdeleted(target) or target.objectName() != 'nameCombo'
            or target.parentWidget() is not dialog or not target.isVisible()):
        return
    controls = _Controls()
    controls[_identity(target)] = target
    items = [dict(id=_identity(target), name='nameCombo', kind='choice',
                  enabled=target.isEnabled(), value=target.currentText(), editable=False)]
    result = dict(installer_open=True, dialog_id=_identity(dialog), title=dialog.windowTitle(),
                  installer_kind=kind, install_job_id=active['job_id'], controls=items)
    refs = [active, dialog, target]
    titles = []
    page = None
    if kind == _FOMOD:
        stacks = dialog.findChildren(QStackedWidget)
        if len(stacks) != 1 or stacks[0].objectName() != 'stepsStack' or stacks[0].window() is not dialog:
            return
        stack = stacks[0]
        refs.append(stack)
        # transformToSmallInstall hides the stack for required-only installs.
        if stack.isVisible():
            page = stack.currentWidget()
            if not isinstance(page, QGroupBox) or not page.isVisible() or page.parentWidget() is not stack:
                return
            refs.append(page)
            titles.append(page.title())
            result['page'] = dict(index=stack.currentIndex(), title=page.title()[:256], id=_identity(page))
    roles = set()
    for widget in dialog.findChildren(QAbstractButton):
        if sip.isdeleted(widget):
            return
        name = widget.objectName()
        if name in _BUTTONS[kind]:
            if (name in roles or not isinstance(widget, QPushButton) or widget.isCheckable()
                    or widget.parentWidget() is not dialog):
                return
            roles.add(name)
        elif kind != _FOMOD or name not in {'choice', 'none'}:
            # E.g. screenshotExpand, combobox internals, and other tool buttons.
            continue
        if not widget.isVisible():
            continue
        item = dict(id=_identity(widget), name=name, enabled=widget.isEnabled(), kind='button',
                    text=widget.text(), checkable=widget.isCheckable(), checked=widget.isChecked())
        if name in {'choice', 'none'}:
            if (page is None or not isinstance(widget, (QRadioButton, QCheckBox))
                    or (name == 'none' and not isinstance(widget, QRadioButton)) or not widget.isCheckable()):
                return
            group = _option_group(widget, page)
            if group is None:
                return
            explicit = widget.group()
            refs.extend((group, explicit))
            titles.append(group.title())
            item.update(group=group.title()[:256], group_id=_identity(explicit if explicit is not None else group),
                        exclusive=_exclusive(widget))
        if item['id'] in controls:
            return
        items.append(item)
        refs.append(widget)
        controls[item['id']] = widget
    if roles != set(_BUTTONS[kind]):
        return
    result['labels'] = [w.text() for w in dialog.findChildren(QLabel)
                        if w.isVisible() and w.parentWidget() is dialog and w.objectName() in {
                            'label', 'label_2', 'label_3', 'label_4', 'versionLabel', 'authorLabel', 'websiteLabel'}]
    controls.refs = refs
    controls.signature = digest(json.dumps([result, titles, active['action'], active['params'].get('name')],
                                           sort_keys=True).encode())
    return result, controls


def _active_dialog(owner, active):
    dialog = None if active is None else QApplication.activeModalWidget()
    evidence = getattr(owner, '_archive_install_evidence', None)
    if dialog is not None and evidence is not None:
        # MO2 pumps events in a modal QProgressDialog while extracting.
        # It cannot choose a destination. Other modals may be a handoff.
        try:
            if (isinstance(dialog, QDialog) and not sip.isdeleted(dialog)
                    and dialog.metaObject().className() == 'QProgressDialog'):
                return None
        except RuntimeError:
            pass  # A disappearing dialog cannot preserve acceptance.
        evidence.pop('fomod_accepted', None)
    return dialog


def state(owner):
    active = _native_archive_job(owner)
    dialog = _active_dialog(owner, active)
    try:
        kind = _kind(dialog)
        inspected = _inspect(dialog, kind, active) if kind else None
    except RuntimeError:
        inspected = None  # A Qt object disappeared during inspection.
    if not inspected:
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
    result, controls = inspected
    old = getattr(owner, 'installer_controls', None)
    # A SIP address can be reused after deletion. Bind the challenge to
    # the actual wrappers and parent job, including the visible group path.
    if (isinstance(old, _Controls) and old.signature == controls.signature
            and len(old.refs) == len(controls.refs) and all(a is b for a, b in zip(old.refs, controls.refs))):
        controls.revision = old.revision
    else:
        controls.revision = uuid4().hex
    result['dialog_revision'] = controls.revision
    owner.installer_dialog = dialog
    owner.installer_controls = controls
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


def _check_destination(owner, job_id):
    dialog = owner.installer_dialog
    active = _native_archive_job(owner)
    expected = active['params'].get('name') if active and active.get('job_id') == job_id else None
    try:
        names = dialog.findChildren(QComboBox)
        if (isinstance(expected, str) and expected and dialog is QApplication.activeModalWidget()
                and len(names) == 1 and not sip.isdeleted(names[0]) and names[0].isVisible()
                and names[0].objectName() == 'nameCombo' and names[0].parentWidget() is dialog
                and names[0].currentText() == expected):
            return expected
    except RuntimeError:
        pass
    raise _InstallerDestinationUnverified(
        'Cannot confirm the approved installer destination. Check the original job and installer name.', job_id)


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
        raise _InstallerPreflightRefusal('The archive target name is fixed by the install request', job_id)
    else:
        raise _InstallerPreflightRefusal('Unsupported installer control', job_id)

    _authorize(owner, params)
    dialog = owner.installer_dialog
    if owner.installer_controls.get(control_id) is not widget or sip.isdeleted(widget):
        raise _InstallerStateChanged('Installer control changed before selection')
    if not widget.isEnabled() or not widget.isVisible():
        raise _InstallerPreflightRefusal('Installer control is unavailable', job_id)
    role = widget.objectName()
    approved = _check_destination(owner, job_id) if role in {'okBtn', 'nextBtn', 'manualBtn'} else None
    # A permissions callback may have replaced the dialog, control or page.
    if state(owner).get('dialog_revision') != current['dialog_revision']:
        raise _InstallerStateChanged('Installer changed before selection')
    # Also covers automatic Quick Install. A nested installer event loop
    # can outlive the context in which installMod was authorized.
    try:
        owner.ops.check_game()
    except ValueError as error:
        raise _InstallerPreflightRefusal(str(error), job_id) from error
    evidence = getattr(owner, '_archive_install_evidence', None)
    parent = owner.active_job
    target = owner.installer_controls[current['controls'][0]['id']]
    owner.installer_controls = {}  # Consume this challenge before any signal can re-enter.
    if widget.isCheckable():
        changed = widget.isChecked() != desired
        if changed:
            widget.click()  # Respect native dependency and exclusivity handling.
        if sip.isdeleted(widget) or widget.isChecked() != desired:
            raise RuntimeError('Native installer did not retain the requested selection; inspect installer_state')
        return {'selection_applied': True, 'changed': changed, 'control_id': control_id,
                'installer_state': state(owner)}
    widget.click()
    # Next also finishes when no further conditional page is visible.
    # Button text (including a translated "Install") is never evidence.
    if (role == 'nextBtn' and evidence is not None and not sip.isdeleted(dialog)
            and not dialog.isVisible() and dialog.result() == QDialog.DialogCode.Accepted.value
            and QApplication.activeModalWidget() is None
            and not sip.isdeleted(target) and target.currentText() == approved
            and _native_archive_job(owner) is parent
            and evidence is getattr(owner, '_archive_install_evidence', None)):
        evidence['fomod_accepted'] = (job_id, approved)
    return {'selection_applied': True, 'control_id': control_id, 'action': 'clicked'}


def accept_quick_install(owner):
    try:
        if _kind(_active_dialog(owner, _native_archive_job(owner))) != _QUICK:
            return
        current = state(owner)
        if current.get('installer_kind') != _QUICK:
            return
        target = current['controls'][0]
        if target['value'] != owner.active_job['params'].get('name'):
            return
        for button in current['controls']:
            if button['name'] == 'okBtn' and button['enabled']:
                choose(owner, {'dialog_id': current['dialog_id'], 'dialog_revision': current['dialog_revision'],
                               'control_id': button['id']})
                return
    except (_InstallerPreflightRefusal, RuntimeError):
        # A stale or deleted Qt control must not escape the automatic timer callback.
        return
