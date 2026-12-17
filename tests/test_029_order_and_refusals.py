"""Direct plugin-order persistence and known, no-change refusals."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import test_bridge


class OrderAndRefusalTests(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.live_locks = self.enterContext(patch('mo2_codex_bridge.operations.live_locks_present',
                                                  create=True, return_value=False))

    def set_plugins(self, names, *, inactive=(), esl=(), light=(), master=(), masters=None):
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda *args: '2.5.2')
        self.enterContext(patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()))
        pl = self.organizer.pl
        pl.order = list(names)
        pl.active = set(names) - set(inactive)
        pl.pluginNames = lambda: list(names)  # Native iteration independent of priority.
        pl.hasLightExtension = lambda name: name in esl
        pl.isLightFlagged = lambda name: name in light
        pl.isMasterFlagged = lambda name: name in master  # .esm extension stays separate.
        pl.masters = lambda name: (masters or {}).get(name, [])
        pl.refresh_indexes()
        pl.write_files()
        return pl

    def read_saved_lists(self):
        return tuple((self.root / 'profile' / filename).read_bytes()
                     for filename in ('modlist.txt', 'loadorder.txt', 'plugins.txt'))

    def assert_preflight(self, action, reason, message, **params):
        pl = self.organizer.pl
        before = self.ops.snapshot()
        saved = self.read_saved_lists()
        self.ops.link_job_backup = Mock()
        with patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as set_order, \
                patch.object(pl, 'setState', wraps=pl.setState) as set_state, \
                patch.object(pl, 'setPriority', wraps=pl.setPriority) as save:
            with self.assertRaisesRegex(ValueError, message) as refusal:
                self.change(action, **params)
            set_order.assert_not_called()
            set_state.assert_not_called()
            save.assert_not_called()
        failure = refusal.exception.bridge_failure
        self.assertEqual(failure['phase'], 'preflight')
        self.assertEqual(failure['reason'], reason)
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertNotIn('backup_id', failure)
        self.assertNotIn('observed_state', failure)
        self.ops.link_job_backup.assert_not_called()
        self.assertFalse((self.root / 'data/backups').exists())
        self.assertEqual(self.read_saved_lists(), saved)
        self.assertEqual(self.ops.snapshot(), before)

    def test_native_refresh_rejects_regular_esp_between_two_masters(self):
        self.set_plugins(('Master.esm', 'Another.esm', 'Anchor.esp', 'Loose.esp'))
        self.assert_preflight('set_plugin_order', 'native_plugin_order_would_change',
                              'MO2 2.5.2 refresh would change',
                              plugins=['Master.esm', 'Loose.esp', 'Another.esm', 'Anchor.esp'])

    def test_inactive_esm_flagged_esp_and_native_esl_extension_count_as_masters(self):
        for master in ('Flagged.esp', 'Light.esl'):
            with self.subTest(master=master):
                self.set_plugins(('Master.esm', master, 'Anchor.esp', 'Loose.esp'),
                                 inactive=(master,), master=('Flagged.esp',), esl=('Light.esl',))
                self.assert_preflight('set_plugin_order', 'native_plugin_order_would_change',
                                      'MO2 2.5.2 refresh would change',
                                      plugins=['Master.esm', 'Loose.esp', master, 'Anchor.esp'])

    def test_light_flagged_esp_is_regular_and_valid_reorder_survives(self):
        order = ['Master.esm', 'Another.esm', 'Anchor.esp', 'LightFlagged.esp']
        pl = self.set_plugins(order, light=('LightFlagged.esp',), masters={'LightFlagged.esp': ['MASTER.ESM']})
        locks = self.root / 'profile/lockedorder.txt'
        locks.write_bytes(b'# MO2\r\n\r\n')
        requested = order[:2] + list(reversed(order[2:]))
        with patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as set_order:
            result = self.change('set_plugin_order', plugins=requested)
            set_order.assert_called_once_with(requested)
        self.assertTrue(result['exact_match'])
        self.assertTrue(result['persisted'])
        self.assertEqual(result['actual'], requested)
        self.assertEqual(self.read_saved_lists()[1].decode().splitlines()[1:], requested)
        self.assertEqual(self.read_saved_lists()[2].decode().splitlines()[1:],
                         ['*' + name for name in requested[1:]])
        self.assertEqual(locks.read_bytes(), b'# MO2\r\n\r\n')
        self.assertTrue((self.root / 'data/backups' / result['backup_id'] / 'before.json').is_file())

    def test_native_extension_fact_does_not_infer_status_from_filename(self):
        order = ['Master.esm', 'Unclassified.esl', 'Anchor.esp']
        self.set_plugins(order, inactive=('Unclassified.esl',))
        # Neither an ordinary plugin nor a master can be inferred when
        # MO2 reports a contradictory extension, even on an inactive row.
        self.assert_preflight('set_plugin_order', 'plugin_header_unknown', 'header.*Unclassified.esl',
                              plugins=['Master.esm', 'Anchor.esp', 'Unclassified.esl'])

    def test_native_dependency_can_keep_a_regular_esp_between_masters(self):
        order = ['Master.esm', 'Required.esp', 'Flagged.esp', 'Anchor.esp', 'Other.esp']
        self.set_plugins(order, master=('Flagged.esp',), masters={'Flagged.esp': ['Required.esp']})
        requested = order[:3] + list(reversed(order[3:]))
        result = self.change('set_plugin_order', plugins=requested)
        self.assertTrue(result['persisted'])
        self.assertEqual(result['actual'], requested)

    def test_required_master_disable_refuses_before_backup(self):
        self.assert_preflight('set_plugin_active', 'required_master_in_use', 'Disable dependent plugins first',
                              plugin='Master.esm', active=False)

    def test_inactive_dependent_allows_disabling_its_non_primary_master(self):
        pl = self.set_plugins(('Master.esm', 'Another.esm', 'Child.esp'), inactive=('Child.esp',),
                              masters={'Child.esp': ['Another.esm']})
        result = self.change('set_plugin_active', plugin='Another.esm', active=False)
        self.assertTrue(result['persisted'])
        self.assertEqual(pl.active, {'Master.esm'})

    def test_incomplete_or_duplicate_order_refuses_before_backup(self):
        for order in (['Master.esm'], ['Master.esm', 'Master.esm', 'Child.esp']):
            with self.subTest(order=order):
                self.assert_preflight('set_plugin_order', 'incomplete_plugin_order',
                                      'Supply every currently visible plugin exactly once', plugins=order)

    def test_missing_profile_refuses_before_backup_or_selection(self):
        self.ops.profile_selector = Mock()
        self.assert_preflight('select_profile', 'unknown_profile', 'Unknown profile or profile selection unavailable',
                              profile='Missing')
        self.ops.profile_selector.assert_not_called()

    def test_native_relationship_check_uses_effective_core_preference_after_wait(self):
        order = ['Master.esm', 'Core.esm', 'Optional.esm', 'Anchor.esp']
        pl = self.set_plugins(order)
        game = self.organizer.managedGame()
        game.primaryPlugins = lambda: ['Master.esm', 'Core.esm']
        self.organizer.managedGame = lambda: game
        (self.root / 'profile/loadorder.txt').write_text('Master.esm\n', encoding='utf-8')
        forced = False

        def finish_pending_save(predicate, timeout):
            nonlocal forced
            self.assertFalse(predicate())
            pl.write_files()
            forced = True
            return predicate()

        self.ops.wait_until = finish_pending_save
        with patch('mo2_codex_bridge.operations.core_prefix_required', side_effect=lambda: forced), \
                patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(ValueError, 'primary plugin prefix') as refusal:
                self.change('set_plugin_order', plugins=['Master.esm', 'Optional.esm', 'Core.esm', 'Anchor.esp'])
            setter.assert_not_called()
        self.assertTrue(forced)
        self.assertEqual(pl.order, order)
        self.assertIs(refusal.exception.bridge_failure['changes_may_have_occurred'], False)

    def test_saved_lock_refuses_meaningful_reorder_at_preflight(self):
        self.set_plugins(('Master.esm', 'Anchor.esp', 'Loose.esp'))
        locks = self.root / 'profile/lockedorder.txt'
        contents = b'# MO2\r\nAnchor.esp|1\r\n'
        locks.write_bytes(contents)
        self.assert_preflight('set_plugin_order', 'native_plugin_order_locked', 'plugin-order locks are present',
                              plugins=['Master.esm', 'Loose.esp', 'Anchor.esp'])
        self.assertEqual(locks.read_bytes(), contents)

    def test_unsaved_native_lock_refuses_meaningful_reorder_at_preflight(self):
        self.set_plugins(('Master.esm', 'Anchor.esp', 'Loose.esp'))
        self.live_locks.return_value = True
        self.assert_preflight('set_plugin_order', 'native_plugin_order_locked', 'plugin-order locks are present',
                              plugins=['Master.esm', 'Loose.esp', 'Anchor.esp'])

    def test_unavailable_native_lock_evidence_refuses_meaningful_reorder_at_preflight(self):
        self.set_plugins(('Master.esm', 'Anchor.esp', 'Loose.esp'))
        self.live_locks.side_effect = RuntimeError('No verified source model')
        self.assert_preflight('set_plugin_order', 'native_plugin_order_locks_unverified',
                              'plugin-order lock state could not be verified',
                              plugins=['Master.esm', 'Loose.esp', 'Anchor.esp'])

    def test_native_lock_added_while_profile_save_is_pending_refuses_before_native_setter(self):
        order = ['Master.esm', 'Anchor.esp', 'Loose.esp']
        pl = self.set_plugins(order)
        (self.root / 'profile/loadorder.txt').write_text('Master.esm\n', encoding='utf-8')

        def finish_pending_save(predicate, timeout):
            if predicate():
                return True
            pl.write_files()
            self.live_locks.return_value = True
            return predicate()

        self.ops.wait_until = finish_pending_save
        with patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(ValueError, 'plugin-order locks are present') as refusal:
                self.change('set_plugin_order', plugins=['Master.esm', 'Loose.esp', 'Anchor.esp'])
            setter.assert_not_called()
        self.assertEqual(pl.order, order)
        failure = refusal.exception.bridge_failure
        self.assertEqual(failure['phase'], 'preflight')
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertTrue((self.root / 'data/backups' / failure['backup_id'] / 'before.json').is_file())

    def test_exact_saved_list_rechecked_after_native_lock_evidence(self):
        order = ['Master.esm', 'Anchor.esp', 'Loose.esp']
        pl = self.set_plugins(order)
        saved = self.root / 'profile/plugins.txt'
        before = saved.read_bytes()

        def lock_evidence(window, names):
            if self.live_locks.call_count == 2:
                saved.write_bytes(before + b'# External edit\r\n')
            return False

        self.live_locks.side_effect = lock_evidence
        with patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(RuntimeError, 'Saved MO2 profile files changed before the native write') as refusal:
                self.change('set_plugin_order', plugins=['Master.esm', 'Loose.esp', 'Anchor.esp'])
            setter.assert_not_called()
        self.assertEqual(pl.order, order)
        failure = refusal.exception.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], False)
        self.assertEqual(saved.read_bytes(), before + b'# External edit\r\n')
        backup = self.root / 'data/backups' / failure['backup_id'] / 'saved-profile/plugins.txt'
        self.assertEqual(backup.read_bytes(), before)
