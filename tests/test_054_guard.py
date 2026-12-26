"""Immediate native idle admission and profile selector effects on disposable models."""
import json
import shutil
import unittest
from unittest.mock import Mock, patch

import test_04rc4_panel as panel
import test_053_refresh as refresh
import test_operation_fixes as fixtures


class NativeAdmission(unittest.TestCase):
    def setUp(self):
        clock = self.clock = refresh.Clock()
        clock.setUp()
        self.addCleanup(clock.doCleanups)
        self.f = clock.fixture()
        self.ops = self.f.ops
        self.ml, self.pl = self.f.organizer.ml, self.f.organizer.pl
        self.folder, _ = self.f.make_disposable()
        self.backups = self.ops.data / 'backups'
        self.payload = {p.name: p.read_bytes() for p in self.folder.iterdir()}
        self.saved = self.files()
        self.args = dict(mod='Disposable', acknowledge_shared_folder=True)
        self.order = ['Master.esm', 'Owned.esp', 'Child.esp']
        self.remove_native = self.ml.removeMod
        self.toggle_native = self.pl.setState
        self.remove = self.observe(self.ml, 'removeMod')
        self.toggle = self.observe(self.pl, 'setState')
        self.order_setter = self.observe(self.pl, 'setLoadOrder')
        self.save = self.observe(self.pl, 'setPriority')

    def observe(self, target, method):
        return self.enterContext(patch.object(target, method, wraps=getattr(target, method)))

    def files(self):
        return {name: (self.f.root / 'profile' / name).read_bytes()
                for name in ('modlist.txt', 'plugins.txt', 'loadorder.txt')}

    def refused(self, action, **params):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.f.change(action, **params)
        failure = caught.exception.bridge_failure
        self.remove.assert_not_called()
        self.toggle.assert_not_called()
        self.order_setter.assert_not_called()
        self.save.assert_not_called()
        self.assertFalse(self.clock.loops)
        self.assertFalse(self.clock.api.history)
        self.assertFalse(self.ops._model_refresh_required)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertEqual(self.files(), self.saved)
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir()}, self.payload)
        self.assertIn('Owned.esp', self.pl.active)
        if 'backup_id' in failure:
            record = self.backups / failure['backup_id']
            self.assertFalse((record / 'result.json').exists())
            self.assertIs(json.loads((record / 'error.json').read_bytes())['changes_may_have_occurred'], False)
        return failure

    def test_initial_busy_refuses_removal_before_backup_or_worker(self):
        self.clock.api.refreshing = 'outside'
        worker = self.observe(self.ops.archive_verifier, 'run')
        failure = self.refused('remove_mod', **self.args)
        self.assertIn('refresh', failure['message'])
        worker.assert_not_called()
        self.assertNotIn('backup_id', failure)
        self.assertEqual(len(self.clock.api.callbacks), 1)
        self.clock.api.finish()
        self.remove.assert_not_called()

    def test_late_busy_inside_removal_validation_keeps_payload(self):
        def report(phase):
            if phase == 'removing-mod':
                self.clock.api.refreshing = 'late'
        self.ops.report_job_phase = report
        failure = self.refused('remove_mod', **self.args)
        self.assertIn('refresh', failure['message'])
        self.assertIn('backup_id', failure)
        self.assertFalse(failure['recovery_details']['payload_backup_created'])

    def test_policy_withdrawn_in_final_idle_probe(self):
        entered = []
        self.ops.report_job_phase = entered.append
        original = self.clock.api.onNextRefresh

        def revoke(callback, immediate):
            queued = original(callback, immediate)
            if 'removing-mod' in entered:
                self.ops.removal_policy_guard = lambda: False
            return queued

        self.clock.api.onNextRefresh = revoke
        failure = self.refused('remove_mod', **self.args)
        self.assertEqual(failure['reason'], 'permanent_removal_disabled')

    def test_late_profile_change_in_idle_probe(self):
        entered = []
        self.ops.report_job_phase = entered.append
        original = self.clock.api.onNextRefresh

        def change(callback, immediate):
            queued = original(callback, immediate)
            if 'removing-mod' in entered:
                self.ops.o.profileName = lambda: 'Other'
            return queued

        self.clock.api.onNextRefresh = change
        self.assertIn('changed', self.refused('remove_mod', **self.args)['message'])

    def test_unknown_or_contradictory_idle_result_is_not_confirmation(self):
        for result, calls in ((None, 1), (False, 0), (False, 2), (True, 1)):
            def probe(callback, immediate):
                for _ in range(calls):
                    callback()
                return result
            with self.subTest(result=result, calls=calls), patch.object(self.clock.api, 'onNextRefresh', probe):
                self.refused('set_plugin_active', plugin='Owned.esp', active=False)

    def test_missing_native_adapter_refuses_instead_of_skipping_probe(self):
        self.ops.wait_for_native_idle = None
        self.ops.o.onNextRefresh = self.clock.api.onNextRefresh
        self.assertIn('unavailable', self.refused('remove_mod', **self.args)['message'])

    def test_idle_remove_preserves_normal_saved_and_recovery_contract(self):
        result = self.f.change('remove_mod', **self.args)
        self.remove.assert_called_once()
        self.assertFalse(self.folder.exists())
        self.assertNotIn('Owned.esp', self.pl.active)
        self.assertFalse(self.ops._model_refresh_required)
        backup = self.backups / result['backup_id']
        for name, old in self.saved.items():
            self.assertNotEqual(self.files()[name], old)
            self.assertEqual((backup / 'saved-profile' / name).read_bytes(), old)
        self.assertEqual(self.clock.api.history, [('requested', True, None), ('finished', 'requested')])

    def test_busy_after_native_removal_still_reports_partial_and_quarantines(self):
        def applied(*args):
            result = self.remove_native(*args)
            self.clock.api.refreshing = 'after'
            return result
        self.remove.side_effect = applied
        with self.assertRaisesRegex(RuntimeError, 'refresh') as caught:
            self.f.change('remove_mod', **self.args)
        self.remove.assert_called_once()
        self.assertFalse(self.folder.exists())
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(caught.exception.bridge_failure['model_refresh_required'])
        self.assertTrue(self.ops._model_refresh_required)
        self.assertFalse(self.clock.api.history)

    def test_busy_plugin_activation_order_and_noop(self):
        self.clock.api.refreshing = 'outside'
        for action, args in (
            ('set_plugin_active', {'plugin': 'Owned.esp', 'active': False}),
            ('set_plugin_order', {'plugins': self.order}),
            ('set_plugin_active', {'plugin': 'Owned.esp', 'active': True}),
            ('set_plugin_order', {'plugins': self.pl.order.copy()}),
        ):
            with self.subTest(action=action, params=args):
                self.assertIn('refresh', self.refused(action, **args)['message'])
        self.assertFalse(self.backups.exists())

    def test_busy_after_plugin_write_policy_check(self):
        for action, args in [('set_plugin_active', {'plugin': 'Owned.esp', 'active': False}),
                             ('set_plugin_order', {'plugins': self.order})]:
            with self.subTest(action=action):
                self.clock.api.refreshing = None
                self.ops.write_policy_guard = lambda: setattr(self.clock.api, 'refreshing', 'late')
                self.assertIn('refresh', self.refused(action, **args)['message'])

    def test_withdrawal_inside_last_plugin_probe_refuses_before_toggle(self):
        def revoke(*, wait=True):
            self.assertFalse(wait)
            if self.backups.exists():
                self.ops.write_policy_guard = Mock(side_effect=RuntimeError('withdrawn'))
        self.ops.wait_for_native_idle = revoke
        failure = self.refused('set_plugin_active', plugin='Owned.esp', active=False)
        self.assertIn('withdrawn', failure['message'])

    def test_remove_revocation_after_refresh_does_not_claim_zero_effects(self):
        def report(phase):
            if phase == 'verifying-removal-saved-state':
                self.ops.removal_policy_guard = lambda: False
        self.ops.report_job_phase = report
        with self.assertRaisesRegex(RuntimeError, 'disabled') as caught:
            self.f.change('remove_mod', **self.args)
        self.remove.assert_called_once()
        self.assertFalse(self.folder.exists())
        self.save.assert_not_called()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])

    def test_idle_plugin_activation_and_order(self):
        self.assertTrue(self.f.change('set_plugin_order', plugins=self.order)['persisted'])
        self.assertEqual(self.pl.order, self.order)
        self.assertTrue(self.f.change('set_plugin_active', plugin='Owned.esp', active=False)['persisted'])
        self.order_setter.assert_called_once()
        self.toggle.assert_called_once()
        self.assertEqual(self.save.call_count, 2)
        self.assertNotIn('Owned.esp', self.pl.active)

    def test_busy_after_setter_blocks_plugin_save_and_preserves_partial(self):
        def applied(*args):
            self.toggle_native(*args)
            self.clock.api.refreshing = 'external'
        self.toggle.side_effect = applied
        with self.assertRaisesRegex(RuntimeError, 'refresh') as caught:
            self.f.change('set_plugin_active', plugin='Owned.esp', active=False)
        self.toggle.assert_called_once()
        self.assertNotIn('Owned.esp', self.pl.active)
        self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], True)
        self.save.assert_not_called()
        self.assertEqual(self.files(), self.saved)

    def test_restore_busy_before_checkpoint_then_idle_control(self):
        backup = self.f.change('set_plugin_order', plugins=self.order)['backup_id']
        self.saved = self.files()
        self.order_setter.reset_mock()
        self.save.reset_mock()
        self.clock.api.refreshing = 'external'
        failure = self.refused('restore_order', backup_id=backup)
        self.assertNotIn('backup_id', failure)
        self.assertEqual(self.pl.order, self.order)
        self.clock.api.finish()
        self.assertTrue(self.f.change('restore_order', backup_id=backup)['persisted'])
        self.assertEqual(self.pl.order, ['Master.esm', 'Child.esp', 'Owned.esp'])


class SelectorAdmission(fixtures.OperationFixture):
    def setUp(self):
        super().setUp()
        shutil.copytree(self.root / 'profile', self.root / 'Other')
        plugin = panel.load_plugin(self.root)
        self.owner = plugin.BridgePlugin()
        self.owner.main_window = Mock()
        self.combo = self.owner.main_window.findChild.return_value
        self.ops.profile_selector = self.owner.select_profile

    def test_proven_selector_refusals_do_not_poison_plugin_reads(self):
        for row, enabled, title, present in [(2, False, 'Other', True), (2, True, 'other', True),
                                              (0, True, 'Other', True), (-1, True, 'Other', True),
                                              (2, True, 'Other', False)]:
            with self.subTest(row=row, enabled=enabled, title=title, present=present):
                self.owner.main_window.findChild.return_value = self.combo if present else None
                self.combo.findText.return_value = row
                self.combo.isEnabled.return_value = enabled
                self.combo.itemText.return_value = title
                with patch.object(self.ops, '_priority_index_unverified', False):
                    with self.assertRaisesRegex(ValueError, 'profile selector') as caught:
                        self.change('select_profile', profile='Other')
                    self.combo.setCurrentIndex.assert_not_called()
                    self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], False)
                    self.assertFalse(self.ops._priority_index_unverified)
                    self.assertTrue(self.ops.dispatch('inventory', dict(kind='plugins', exact='Child.esp'))['items'])

    def test_attempted_selector_still_latches_even_if_setter_raises(self):
        self.combo.findText.return_value = 2
        self.combo.itemText.return_value = 'Other'
        self.combo.setCurrentIndex.side_effect = ValueError('native fault')
        with self.assertRaisesRegex(ValueError, 'native fault') as caught:
            self.change('select_profile', profile='Other')
        self.combo.setCurrentIndex.assert_called_once_with(2)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.ops._priority_index_unverified)
        with self.assertRaisesRegex(RuntimeError, 'index is unverified'):
            self.change('select_profile', profile='Other')
        self.combo.setCurrentIndex.assert_called_once()
