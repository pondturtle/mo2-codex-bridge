"""Known installer widget roles and revision lifetime."""
import unittest
from unittest.mock import patch

import test_dialogs_safety as qt


class InstallerRoles(unittest.TestCase):
    setUp = qt.InstallerChoiceTests.setUp
    tearDown = qt.InstallerChoiceTests.tearDown
    request = qt.InstallerChoiceTests.request

    def show(self, quick=False):
        self.dialog._name = 'SimpleInstallDialog' if quick else 'FomodInstallerDialog'
        self.dialog.title = 'Instalace'
        self.dialog.populate([])
        self.owner._archive_install_evidence = {}
        self.combo = self.dialog.findChild(qt.Combo, 'nameCombo')
        self.forward = self.button('okBtn' if quick else 'nextBtn')

    def button(self, role):
        return self.dialog.findChild(qt.Button, role)

    def test_unrelated_localized_or_lookalike_dialog_has_no_challenge(self):
        for name, cls in [('ReviewDialog', 'ReviewDialog'), ('FomodInstallerDialog', 'ReviewDialog'),
                          ('SimpleInstallDialog', 'QDialog'), ('OtherSimpleInstallDialog', 'ReviewDialog')]:
            with self.subTest(name=name):
                self.show(quick='Simple' in name)
                self.dialog._name = name
                self.dialog.native_class = cls
                self.dialog.title = 'Mod installation details'
                state = qt.dialogs.state(self.owner)
                qt.dialogs.accept_quick_install(self.owner)
                self.assertEqual(self.forward.clicks, 0)
                self.assertFalse(state['installer_open'])
                self.assertTrue(state['user_action_required'])
                self.assertNotIn('controls', state)

    def test_destination_combo_never_changes(self):
        for action in ('install_archive', 'update_archive'):
            self.owner.active_job['action'] = action
            for quick in (False, True):
                with self.subTest(action=action, quick=quick):
                    self.show(quick)
                    with self.assertRaises(ValueError):
                        qt.dialogs.choose(self.owner, self.request(self.combo, index=1))
                    self.assertEqual(self.combo.index, 0)

    def test_wrong_name_refuses_fresh_and_stale_handoffs_but_preserves_cancel(self):
        for action in ('install_archive', 'update_archive'):
            self.owner.active_job['action'] = action
            for quick in (False, True):
                self.show(quick)
                for button in (self.forward, self.button('manualBtn')):
                    with self.subTest(action=action, role=button.objectName()):
                        self.combo.index = 0
                        stale = self.request(button)
                        self.combo.index = 1
                        with self.assertRaisesRegex(ValueError, 'Installer changed'):
                            qt.dialogs.choose(self.owner, stale)
                        with self.assertRaisesRegex(ValueError, 'destination') as error:
                            qt.dialogs.choose(self.owner, self.request(button))
                        self.assertEqual(error.exception.bridge_failure['install_job_id'], 'fixtureinstall')
                        self.assertEqual(button.clicks, 0)
                cancel = self.button('cancelBtn')
                qt.dialogs.choose(self.owner, self.request(cancel))
                self.assertEqual(cancel.clicks, 1)
                self.combo.index = 0
                manual = self.button('manualBtn')
                qt.dialogs.choose(self.owner, self.request(manual))
                self.assertEqual(manual.clicks, 1)
                self.assertEqual(self.owner._archive_install_evidence, {})

    def test_late_name_or_modal_change_blocks_manual_transfer_and_next(self):
        for role in ('manualBtn', 'nextBtn'):
            for drift in ('target', 'modal'):
                with self.subTest(role=role, drift=drift):
                    self.show()
                    qt.Application.dialog = self.dialog
                    button = self.button(role)
                    checks = []

                    def policy(*args):
                        checks.append(True)
                        if len(checks) == 2:
                            if drift == 'target':
                                self.combo.index = 1
                            else:
                                qt.Application.dialog = qt.Dialog()
                        return True

                    self.owner.organizer.pluginSetting = policy
                    with self.assertRaises(ValueError):
                        qt.dialogs.choose(self.owner, self.request(button))
                    self.assertEqual(button.clicks, 0)

    def test_partial_and_ambiguous_shapes_cannot_be_operated(self):
        for quick in (False, True):
            for fault in ('missing', 'hidden', 'duplicate', 'extra_action', 'nested', 'deleted'):
                with self.subTest(quick=quick, fault=fault):
                    self.show(quick)
                    before = self.request(self.forward)
                    if fault == 'missing':
                        self.dialog.children.remove(self.combo)
                    elif fault == 'hidden':
                        self.combo.visible = False
                    elif fault == 'duplicate':
                        self.dialog.children.append(qt.Combo('nameCombo'))
                    elif fault == 'extra_action':
                        self.dialog.children.append(qt.Button(self.forward.objectName()))
                    elif fault == 'nested':
                        self.forward.parent = qt.Dialog()
                    else:
                        self.forward.deleted = True
                    self.assertFalse(qt.dialogs.state(self.owner)['installer_open'])
                    with self.assertRaises(ValueError):
                        qt.dialogs.choose(self.owner, before)
                    qt.dialogs.accept_quick_install(self.owner)
                    self.assertEqual(self.forward.clicks, 0)

    def test_same_sip_address_with_a_new_wrapper_invalidates_authorization(self):
        for target in ('dialog', 'button', 'name', 'job'):
            with self.subTest(target=target):
                self.show()
                qt.Application.dialog = self.dialog
                old = self.request(self.forward)
                if target == 'dialog':
                    previous = self.dialog
                    replacement = qt.Dialog(title=previous.title)
                    replacement.children = previous.children
                    for widget in replacement.children:
                        if widget.parent is previous:
                            widget.parent = replacement
                    qt.Application.dialog = replacement
                elif target == 'job':
                    previous = self.owner.active_job
                    self.owner.active_job = replacement = dict(previous)
                else:
                    previous = self.forward if target == 'button' else self.combo
                    replacement = qt.Button('nextBtn') if target == 'button' else qt.Combo('nameCombo', previous.values)
                    replacement.parent = self.dialog
                    self.dialog.children[self.dialog.children.index(previous)] = replacement
                with patch.object(qt.fakeqt.sip, 'unwrapinstance', lambda w: id(previous if w is replacement else w)):
                    with self.assertRaisesRegex(ValueError, 'Installer changed'):
                        qt.dialogs.choose(self.owner, old)
                self.assertEqual(self.forward.clicks, 0)
                if target == 'button':
                    self.assertEqual(replacement.clicks, 0)

    def test_radio_groups_and_captions_follow_visible_page(self):
        self.show()
        first, second, none = qt.Radio(text='Yes'), qt.Radio(text='Yes'), qt.Radio('none', 'None')
        required, hidden = qt.Choice(checked=True), qt.Choice()
        required.enabled = hidden.visible = False
        self.dialog.populate([first, second, none, required, hidden])
        group = qt.Box(text='Materials')
        group.parent = self.dialog.stack.page
        second.parent = none.parent = group
        initial = qt.dialogs.state(self.owner)
        choices = {row['id']: row for row in initial['controls'] if row.get('checkable')}
        self.assertNotIn(str(id(hidden)), choices)
        self.assertFalse(choices[str(id(required))]['enabled'])
        self.assertEqual(choices[str(id(second))]['group'], 'Materials')
        self.assertNotEqual(choices[str(id(first))]['group_id'], choices[str(id(second))]['group_id'])
        self.assertEqual(choices[str(id(second))]['group_id'], choices[str(id(none))]['group_id'])
        self.assertEqual(initial['page']['title'], 'Step 1')
        for widget in (group, self.dialog.stack.page):
            request = self.request(second, checked=True)
            widget._text += ' changed'
            with self.assertRaisesRegex(ValueError, 'Installer changed'):
                qt.dialogs.choose(self.owner, request)
            self.assertEqual(second.clicks, 0)
        qt.dialogs.choose(self.owner, self.request(none, checked=True))
        self.assertEqual(none.clicks, 1)
        with self.assertRaises(ValueError):
            qt.dialogs.choose(self.owner, self.request(required, checked=False))
        self.assertEqual(required.clicks, 0)

    def test_only_accepted_fomod_next_is_reported_to_parent(self):
        for required_only in (False, True):
            with self.subTest(required_only=required_only):
                self.dialog = qt.Application.dialog = qt.Dialog()
                self.show()
                evidence = self.owner._archive_install_evidence
                self.forward._text = 'Instalovat'
                if required_only:
                    self.dialog.stack.visible = False
                    self.dialog.stack.page = None
                else:
                    self.forward.on_click = lambda: setattr(self.dialog.stack, 'index', 1)
                    old = self.request(self.forward)
                    qt.dialogs.choose(self.owner, old)
                    self.assertEqual(evidence, {})
                    back = self.button('prevBtn')
                    back.on_click = lambda: setattr(self.dialog.stack, 'index', 0)
                    qt.dialogs.choose(self.owner, self.request(back))
                    self.assertEqual(back.clicks, 1)
                    with self.assertRaisesRegex(ValueError, 'Installer changed'):
                        qt.dialogs.choose(self.owner, old)
                self.forward.on_click = self.dialog.finish
                qt.dialogs.choose(self.owner, self.request(self.forward))
                self.assertEqual(evidence, {'fomod_accepted': ('fixtureinstall', 'fixture AI MADE')})
                self.assertEqual(self.forward.clicks, 1 if required_only else 2)

    def test_rejected_dialog_or_manual_handoff_clears_previous_evidence(self):
        for quick in (True, False):
            with self.subTest(quick=quick):
                self.dialog = qt.Application.dialog = qt.Dialog()
                self.show(quick)
                evidence = self.owner._archive_install_evidence
                evidence['fomod_accepted'] = ('fixtureinstall', 'fixture AI MADE')
                button = self.button('manualBtn') if quick else self.forward
                button.on_click = lambda: setattr(self.dialog, 'visible', False)
                qt.dialogs.choose(self.owner, self.request(button))
                self.assertEqual(evidence, {})

    def test_non_installer_controls_are_neither_exposed_nor_clicked(self):
        self.show()
        extra = qt.Button('screenshotExpand')
        self.dialog.populate([extra, qt.Line('name', 'private'), qt.Label('unrelated', 'private')])
        state = qt.dialogs.state(self.owner)
        self.assertNotIn('private', str(state))
        self.assertNotIn('screenshotExpand', str(state))
        with self.assertRaises(ValueError):
            qt.dialogs.choose(self.owner, self.request(extra))
        self.assertEqual(extra.clicks, 0)

    def test_extraction_progress_preserves_but_never_supplies_acceptance(self):
        for observer in (qt.dialogs.state, qt.dialogs.accept_quick_install):
            with self.subTest(observer=observer.__name__):
                self.dialog = qt.Application.dialog = qt.Dialog()
                self.show()
                evidence = self.owner._archive_install_evidence
                self.forward.on_click = self.dialog.finish
                qt.dialogs.choose(self.owner, self.request(self.forward))
                progress = qt.Application.dialog = qt.Dialog('extraction')
                progress.native_class = 'QProgressDialog'
                result = observer(self.owner)
                if result is not None:
                    self.assertFalse(result['installer_open'])
                    self.assertFalse(result.get('user_action_required'))
                    self.assertNotIn('controls', result)
                accepted = {'fomod_accepted': ('fixtureinstall', 'fixture AI MADE')}
                self.assertEqual(evidence, accepted)
                evidence.clear()
                observer(self.owner)
                self.assertEqual(evidence, {})
                evidence.update(accepted)
                progress._name, progress.native_class = 'QProgressDialog', 'OtherDialog'
                observer(self.owner)
                self.assertEqual(evidence, {})

    def test_modal_after_acceptance_invalidates_evidence_even_without_a_choice(self):
        for observer in (qt.dialogs.state, qt.dialogs.accept_quick_install):
            with self.subTest(observer=observer.__name__):
                self.dialog = qt.Application.dialog = qt.Dialog()
                self.show()
                self.forward.on_click = self.dialog.finish
                qt.dialogs.choose(self.owner, self.request(self.forward))
                observer(self.owner)
                self.assertIn('fomod_accepted', self.owner._archive_install_evidence)
                qt.Application.dialog = qt.Dialog('ReviewDialog')
                observer(self.owner)
                self.assertEqual(self.owner._archive_install_evidence, {})

    def test_name_changed_in_native_accept_handler_is_not_parent_evidence(self):
        self.show()

        def respond():
            self.combo.index = 1
            self.dialog.finish()

        self.forward.on_click = respond
        qt.dialogs.choose(self.owner, self.request(self.forward))
        self.assertEqual(self.forward.clicks, 1)
        self.assertEqual(self.owner._archive_install_evidence, {})
