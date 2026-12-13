"""Verify routine writers leave discordant native profile lists intact."""
import unittest
from unittest.mock import patch

import test_bridge


class RoutineSavedProfileTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def saved(self, name):
        return self.root / 'profile' / name

    def backed_up(self, backup_id, name):
        return self.root / 'data/backups' / backup_id / 'saved-profile' / name

    def record_mismatch(self, action, error_hint, **params):
        with self.assertRaisesRegex(RuntimeError, error_hint) as failure:
            self.change(action, **params)
        report = failure.exception.bridge_failure
        self.assertFalse(report['changes_may_have_occurred'])
        self.assertEqual(report['recovery_details']['stage'], 'verify-saved-baseline')
        return report['backup_id']

    def add_other(self):
        pl = self.organizer.pl
        pl.order.append('Other.esp')
        pl.active.add('Other.esp')
        pl.refresh_indexes()
        pl.write_files()

    def test_unrelated_saved_mod_toggle_refuses_both_routine_mod_writes(self):
        ml = self.organizer.ml
        raw = b'\xef\xbb\xbf# Existing profile\r\n-B\r\n+A\r\n'
        self.saved('modlist.txt').write_bytes(raw)
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as move):
            for action, args in [('set_mod_active', {'active': False}),
                                 ('set_mod_priority', {'priority': 1})]:
                with self.subTest(action=action):
                    backup_id = self.record_mismatch(action, r"saved row '-b', expected '\+b'",
                                                     mod='A', **args)
                    self.assertEqual(self.backed_up(backup_id, 'modlist.txt').read_bytes(), raw)
                    self.assertEqual(self.saved('modlist.txt').read_bytes(), raw)
        toggle.assert_not_called()
        move.assert_not_called()
        self.assertEqual(ml.active, {'A', 'B'})
        self.assertEqual(ml.order, ['A', 'B'])

    def test_unrelated_saved_plugin_toggle_refuses_both_routine_plugin_writes(self):
        self.add_other()
        pl = self.organizer.pl
        raw = b'# Original\r\n*Child.esp\r\nOther.esp\r\n'
        self.saved('plugins.txt').write_bytes(raw)
        loadorder = self.saved('loadorder.txt').read_bytes()
        with (patch.object(pl, 'setState', wraps=pl.setState) as toggle,
              patch.object(pl, 'setLoadOrder', wraps=pl.setLoadOrder) as order):
            for action, args in [('set_plugin_active', {'plugin': 'Child.esp', 'active': False}),
                                 ('set_plugin_order', {'plugins': ['Master.esm', 'Other.esp', 'Child.esp']})]:
                with self.subTest(action=action):
                    backup_id = self.record_mismatch(action, r'activation differs.*(?i:Other.esp)', **args)
                    self.assertEqual(self.backed_up(backup_id, 'plugins.txt').read_bytes(), raw)
                    self.assertEqual(self.backed_up(backup_id, 'loadorder.txt').read_bytes(), loadorder)
                    self.assertEqual(self.saved('plugins.txt').read_bytes(), raw)
                    self.assertEqual(self.saved('loadorder.txt').read_bytes(), loadorder)
        toggle.assert_not_called()
        order.assert_not_called()
        self.assertEqual(pl.commit_calls, [])

    def test_distinct_windows_mod_spellings_cannot_satisfy_saved_baseline(self):
        ml = self.organizer.ml
        ml.order.remove('B')
        ml.active.remove('B')
        self.organizer.createMod('Strasse')
        ml.active.add('Strasse')
        raw = '# Existing profile\n+Stra\u00dfe\n+A\n'.encode()
        self.saved('modlist.txt').write_bytes(raw)
        with patch.object(ml, 'setActive', wraps=ml.setActive) as toggle:
            backup_id = self.record_mismatch('set_mod_active', 'modlist.txt differs', mod='A', active=False)
        toggle.assert_not_called()
        self.assertEqual(self.backed_up(backup_id, 'modlist.txt').read_bytes(), raw)
        self.assertEqual(self.saved('modlist.txt').read_bytes(), raw)

    def test_native_legacy_unmarked_mod_row_is_enabled(self):
        raw = b'# Original\r\n B\r\n+A\r\n'
        self.saved('modlist.txt').write_bytes(raw)
        result = self.change('set_mod_active', mod='A', active=False)
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(self.backed_up(result['backup_id'], 'modlist.txt').read_bytes(), raw)
        self.assertIn(b'+B', self.saved('modlist.txt').read_bytes())

    def test_native_inactive_unavailable_plugin_rows_are_allowed_and_preserved(self):
        loadorder = b'# Original\r\nMaster.esm\r\nUnavailable.esp\r\nChild.esp\r\n'
        saved = b'# Original\r\nUNAVAILABLE.ESP\r\n*Child.esp\r\n'
        self.saved('loadorder.txt').write_bytes(loadorder)
        self.saved('plugins.txt').write_bytes(saved)
        toggled_mod = self.change('set_mod_active', mod='A', active=False)
        toggled_plugin = self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertTrue(toggled_mod['modlist_persisted'])
        self.assertTrue(toggled_plugin['persisted'])
        for result in (toggled_mod, toggled_plugin):
            backup_id = result['backup_id']
            self.assertEqual(self.backed_up(backup_id, 'plugins.txt').read_bytes(), saved)
            self.assertEqual(self.backed_up(backup_id, 'loadorder.txt').read_bytes(), loadorder)
        self.assertNotIn(b'Unavailable.esp', self.saved('loadorder.txt').read_bytes())

    def test_unknown_active_dangling_duplicate_and_reordered_rows_refuse_native_write(self):
        pl = self.organizer.pl
        cases = [
            ('Master.esm\nUnavailable.esp\nChild.esp', '*Unavailable.esp\n*Child.esp'),
            ('Master.esm\nUnavailable.esp\nChild.esp', '*Child.esp'),
            ('Master.esm\nUnavailable.esp\nChild.esp', 'Unavailable.esp\nUnavailable.esp\n*Child.esp'),
            ('Master.esm\nUnavailable.esp\nUnavailable.esp\nChild.esp', 'Unavailable.esp\n*Child.esp'),
            ('Master.esm\nUnavailable.esp\nChild.esp', '*Child.esp\nUnavailable.esp'),
            ('Child.esp\nUnavailable.esp\nMaster.esm', '*Child.esp\nUnavailable.esp'),
            ('Master.esm\nChild.esp', 'Unavailable.esp\n*Child.esp'),
            ('Master.esm\nfolder/Unavailable.esp\nChild.esp', 'folder/Unavailable.esp\n*Child.esp'),
        ]
        with patch.object(pl, 'setState', wraps=pl.setState) as setter:
            for order, states in cases:
                with self.subTest(order=order, states=states):
                    self.saved('loadorder.txt').write_text(order + '\n', encoding='utf-8')
                    self.saved('plugins.txt').write_text(states + '\n', encoding='utf-8')
                    self.record_mismatch('set_plugin_active', 'Saved MO2 profile differs',
                                         plugin='Child.esp', active=False)
        setter.assert_not_called()
        self.assertEqual(pl.commit_calls, [])

    def test_mod_activation_refresh_cannot_overwrite_divergent_plugins(self):
        self.add_other()
        ml = self.organizer.ml
        raw = b'# Original\n*Child.esp\nOther.esp\n'
        self.saved('plugins.txt').write_bytes(raw)
        with patch.object(ml, 'setActive', wraps=ml.setActive) as setter:
            backup_id = self.record_mismatch('set_mod_active', r'activation differs.*(?i:Other.esp)',
                                             mod='A', active=False)
        setter.assert_not_called()
        self.assertEqual(self.backed_up(backup_id, 'plugins.txt').read_bytes(), raw)
        self.assertEqual(self.saved('plugins.txt').read_bytes(), raw)

    def test_existing_native_save_can_finish_before_plugin_setter(self):
        self.add_other()
        pl = self.organizer.pl
        self.saved('plugins.txt').write_bytes(b'# MO2\n*Child.esp\nOther.esp\n')
        polls = []

        def wait(predicate, _timeout):
            if not polls:
                polls.append(predicate())
                pl.write_files()
            return predicate()

        self.ops.wait_until = wait
        result = self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertEqual(polls, [False])
        self.assertTrue(result['persisted'])
        preserved = self.backed_up(result['backup_id'], 'plugins.txt').read_bytes()
        self.assertIn(b'*Other.esp', preserved)
        self.assertIn(b'*Child.esp', preserved)
        self.assertNotIn(b'*Child.esp', self.saved('plugins.txt').read_bytes())

    def test_live_revision_change_during_native_wait_refuses_mod_setter(self):
        ml = self.organizer.ml
        path = self.saved('modlist.txt')
        path.write_bytes(b'# MO2\n-B\n+A\n')

        def wait(predicate, _timeout):
            self.assertFalse(predicate())
            pl = self.organizer.pl
            pl.active.remove('Child.esp')
            # Leave the plugin save pending so only the live revision differs
            # from the planned state when the mod-list writer catches up.
            ml.write_files()
            return predicate()

        self.ops.wait_until = wait
        with (patch.object(ml, 'setPriority', wraps=ml.setPriority) as setter,
              self.assertRaisesRegex(ValueError, 'state changed before the native') as failure):
            self.change('set_mod_priority', mod='A', priority=1)
        setter.assert_not_called()
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('Child.esp', self.organizer.pl.active)

    def test_final_guard_rechecks_saved_bytes_after_backup(self):
        import mo2_codex_bridge.operations as operations

        path = self.saved('modlist.txt')
        original = path.read_bytes()
        outside = b'# MO2\n-B\n+A\n'
        keep = operations.keep_profile_files

        def preserve(destination, files, **kwargs):
            keep(destination, files, **kwargs)
            path.write_bytes(outside)

        ml = self.organizer.ml
        with (patch.object(operations, 'keep_profile_files', side_effect=preserve),
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as setter):
            backup_id = self.record_mismatch('set_mod_priority', 'files changed before the native write',
                                             mod='A', priority=1)
        setter.assert_not_called()
        self.assertEqual(path.read_bytes(), outside)
        self.assertEqual(self.backed_up(backup_id, 'modlist.txt').read_bytes(), original)

    def test_write_permission_revoked_during_pending_native_save_stops_plugin_write(self):
        self.add_other()
        pl = self.organizer.pl
        self.saved('plugins.txt').write_bytes(b'# MO2\n*Child.esp\nOther.esp\n')
        writes_allowed = True

        def wait(predicate, _timeout):
            nonlocal writes_allowed
            self.assertFalse(predicate())
            pl.write_files()
            writes_allowed = False
            return predicate()

        def check_policy():
            if not writes_allowed:
                raise RuntimeError('Changes are disabled in MO2 Codex Bridge settings')

        self.ops.wait_until = wait
        self.ops.write_policy_guard = check_policy
        with patch.object(pl, 'setState', wraps=pl.setState) as setter:
            self.record_mismatch('set_plugin_active', 'Changes are disabled', plugin='Child.esp', active=False)
        setter.assert_not_called()
        self.assertIn('Child.esp', pl.active)
        self.assertEqual(pl.commit_calls, [])

    def test_plugin_save_signal_does_not_overwrite_new_disk_change(self):
        self.add_other()
        pl = self.organizer.pl
        setter = pl.setState
        outside = b'# MO2\n*Child.esp\nOther.esp\n'

        def change_external(name, state):
            setter(name, state)
            self.saved('plugins.txt').write_bytes(outside)

        with (patch.object(pl, 'setState', side_effect=change_external),
              self.assertRaisesRegex(RuntimeError, 'files changed before the native write') as failure):
            self.change('set_plugin_active', plugin='Child.esp', active=False)
        self.assertEqual(self.saved('plugins.txt').read_bytes(), outside)
        self.assertEqual(pl.commit_calls, [])
        self.assertNotIn('Child.esp', pl.active)
        self.assertTrue(failure.exception.bridge_failure['changes_may_have_occurred'])
