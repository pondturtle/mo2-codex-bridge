"""Priority handoff, index quarantine and recovery with real saved lists."""
import json
import os
import unittest
from unittest.mock import patch, Mock

import test_bridge
import test_priority_index_refresh as priority
from mo2_codex_bridge import plugin_order_locks


class HandoffTests(unittest.TestCase):
    change = test_bridge.BridgeTests.change
    assert_unverified = priority.PriorityRefreshTests.assert_conflicts_unverified

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.ops.conflict_scans.close)
        self.ml = self.organizer.ml
        self.backups = self.ops.data / 'backups'
        self.saved = self.root / 'profile' / 'modlist.txt'
        self.intent = dict(mod='A', anchor='B', position='after')
        self.ops.refresh = Mock()

    def prepare(self, named=False):
        if not named:
            return lambda: self.change('set_mod_priority', mod='A', priority=1)
        plan = self.ops.dispatch('preview_mod_change', dict(action='place_mod', **self.intent))
        return lambda: self.ops.dispatch('place_mod', dict(self.intent, **{
            k: plan[k] for k in ('plan_token', 'expected_profile', 'expected_revision')}))

    def fail_before_setter(self, action):
        with patch.object(self.ml, 'setPriority', wraps=self.ml.setPriority) as setter:
            with self.assertRaises((ValueError, RuntimeError, OSError)) as caught:
                action()
        self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
        setter.assert_not_called()
        self.ops.refresh.assert_not_called()
        self.assertEqual(self.ml.order, ['A', 'B'])
        return caught.exception

    def noop(self):
        return self.change('set_mod_priority', mod='A', priority=0)

    def test_expiry_inside_placement_prevents_native_edit(self):
        def expire():
            self.ops.mod_previews.require_current = Mock(side_effect=ValueError('expired'))

        self.assertIn('expired', str(self.at_entry(expire, True)))

    def test_profile_switch_inside_final_policy_check_blocks_setter(self):
        def arm():
            self.ops.write_policy_guard = lambda: setattr(self.organizer, 'profileName', lambda: 'Other')

        self.at_entry(arm, True)

    def test_numeric_noop_inspects_state_without_recovery_or_effect(self):
        self.ops.link_job_backup = Mock()
        raw = self.saved.read_bytes()
        with patch.object(self.ml, 'setPriority') as setter:
            result = self.noop()
        self.assertTrue(result['no_op'] and result['modlist_persisted'])
        self.assertEqual((result['name'], result['priority']), ('A', 0))
        self.assertFalse(result['changes_may_have_occurred'])
        self.assertNotIn('backup_id', result)
        self.assertFalse(self.backups.exists())
        self.ops.link_job_backup.assert_not_called()
        self.ops.refresh.assert_not_called()
        setter.assert_not_called()
        self.assertEqual(raw, self.saved.read_bytes())

    @unittest.skipUnless(os.name == 'nt', 'Windows share mode')
    def test_final_priority_policy_keeps_saved_proof_pinned_without_refresh(self):
        for named, unchanged in ((False, False), (True, False), (True, True)):
            with self.subTest(named=named, unchanged=unchanged):
                self.ml.order[:] = ['A', 'B']
                self.ml.active.discard('B')
                self.ml.write_files()
                self.intent['position'] = 'before' if unchanged else 'after'
                apply = self.prepare(named)
                probes = []

                def challenge():
                    # Final guard after a move, or the final no-op approval.
                    if unchanged or self.ml.order == ['B', 'A']:
                        try:
                            with self.saved.open('r+b'):
                                probes.append('writable')
                        except PermissionError:
                            probes.append('pinned')

                with patch.object(self.ops, 'write_policy_guard', challenge):
                    self.assertTrue(apply()['modlist_persisted'])
                self.assertTrue(probes)
                self.assertEqual(probes[-1], 'pinned')
                self.ops.refresh.assert_not_called()
                with self.saved.open('r+b'):
                    pass  # The writer exclusion ends with verification.

    def test_numeric_noop_requires_saved_baseline_and_authority(self):
        raw = self.saved.read_bytes()
        self.saved.write_bytes(b'-B\n+A\n')
        self.fail_before_setter(self.noop)
        self.saved.write_bytes(raw)
        self.ops.write_policy_guard = Mock(side_effect=RuntimeError('disabled'))
        self.fail_before_setter(self.noop)
        self.assertFalse(self.backups.exists())

    def test_noop_does_not_accept_boolean_or_unavailable_mod(self):
        self.fail_before_setter(lambda: self.change('set_mod_priority', mod='A', priority=False))
        self.ml.allModsByProfilePriority = lambda: self.ml.order + ['Unresolved']
        self.fail_before_setter(self.noop)

    def test_busy_before_planning_blocks_both_routes(self):
        named = self.prepare(True)
        self.ops.wait_for_native_idle = Mock(side_effect=RuntimeError('busy'))
        for action in (self.prepare(), named, self.noop):
            with self.subTest(action=action):
                self.assertIn('busy', str(self.fail_before_setter(action)))
        self.ops.wait_for_native_idle.assert_called_with(wait=False)
        self.assertFalse(self.backups.exists())

    def at_entry(self, inject, named):
        planned = self.prepare(named)
        original = self.ops.move_mod

        def late(*args, **kwargs):
            inject()
            return original(*args, **kwargs)

        with patch.object(self.ops, 'move_mod', side_effect=late) as handoff:
            error = self.fail_before_setter(planned)
        handoff.assert_called_once()
        return error

    def test_index_becomes_busy_only_at_native_entry(self):
        for named in (False, True):
            with self.subTest(named=named):
                self.ops.wait_for_native_idle = None

                def inject():
                    self.ops.wait_for_native_idle = Mock(side_effect=RuntimeError('busy'))

                self.assertIn('busy', str(self.at_entry(inject, named)))

    def test_edit_after_planning_preserves_external_modlist_bytes(self):
        raw = self.saved.read_bytes()
        for named in (False, True):
            with self.subTest(named=named):
                self.saved.write_bytes(raw)
                self.at_entry(lambda: self.saved.write_bytes(b'# edited\n' + raw), named)
                self.assertEqual(self.saved.read_bytes(), b'# edited\n' + raw)

    def test_new_unresolved_row_at_handoff_cannot_be_omitted(self):
        for named in (False, True):
            with self.subTest(named=named):
                self.at_entry(lambda: setattr(self.ml, 'allModsByProfilePriority',
                                              lambda: self.ml.order + ['missing']), named)
                del self.ml.allModsByProfilePriority

    def test_new_lock_at_handoff_blocks_both_routes(self):
        for named in (False, True):
            late = []
            with self.subTest(named=named), patch.object(plugin_order_locks, '_live_locked_names',
                                                         lambda *_: iter(late)):
                self.at_entry(lambda: late.append('Child.esp'), named)

    def test_new_lock_since_named_preview_invalidates_approval(self):
        apply = self.prepare(True)
        with patch.object(plugin_order_locks, '_live_locked_names', lambda *_: iter(['Child.esp'])):
            self.fail_before_setter(apply)
        self.assertFalse(self.backups.exists())

    def test_revocation_at_entry_does_not_call_setter(self):
        for named in (False, True):
            self.ops.write_policy_guard = None

            def revoke():
                self.ops.write_policy_guard = Mock(side_effect=RuntimeError('revoked'))

            with self.subTest(named=named):
                self.assertIn('revoked', str(self.at_entry(revoke, named)))

    def test_tool_start_inside_final_probe_blocks_setter(self):
        def start():
            self.ops.wait_for_native_idle = lambda *, wait=True: self.ops.running.add('Fixture')

        self.at_entry(start, True)

    def test_noop_repair_after_post_refresh_lock_preserves_recovery(self):
        for named in (False, True):
            late = []
            self.ml.order[:] = ['A', 'B']
            self.ml.write_files()
            self.ops.refresh = Mock(side_effect=lambda: late.append('Child.esp'))
            with self.subTest(named=named), patch.object(plugin_order_locks, '_live_locked_names',
                                                         lambda *_: iter(late)):
                with self.assertRaises((ValueError, RuntimeError)) as caught:
                    self.prepare(named)()
                self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
                self.assert_unverified()
                self.ops.refresh = Mock()
                late.clear()
                with patch.object(self.ml, 'setPriority') as setter:
                    result = self.prepare()()
                setter.assert_not_called()
                self.assertTrue(result['priority_index_refreshed'])
                self.ops.refresh.assert_called_once()
                self.assertTrue((self.backups / result['backup_id'] / 'before.json').is_file())
                self.assertFalse(self.ops._priority_index_unverified)

    def test_lock_arriving_during_final_disk_check_keeps_index_uncertain(self):
        reader = self.ops._read_routine_profile_files
        locked = []

        def observe(*args, **kwargs):
            result = reader(*args, **kwargs)
            if self.ops.refresh.called:
                locked.append('Child.esp')
            return result

        with (patch.object(self.ops, '_read_routine_profile_files', side_effect=observe),
              patch.object(plugin_order_locks, '_live_locked_names', lambda *_: iter(locked)),
              self.assertRaises((ValueError, RuntimeError)) as caught):
            self.prepare()()
        self.assertTrue(locked)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assert_unverified()

    def test_second_refresh_after_callback_prevents_clean_receipt(self):
        self.ops.wait_for_native_idle = Mock()
        self.ops.refresh.side_effect = lambda: setattr(self.ops.wait_for_native_idle, 'side_effect',
                                                       RuntimeError('overlap after callback'))
        with self.assertRaisesRegex(RuntimeError, 'overlap after callback'):
            self.prepare()()
        self.assert_unverified()

    def test_post_refresh_revocation_keeps_index_uncertain(self):
        def revoke():
            self.ops.write_policy_guard = Mock(side_effect=RuntimeError('revoked'))

        self.ops.refresh.side_effect = revoke
        with self.assertRaisesRegex(RuntimeError, 'revoked'):
            self.prepare(True)()
        self.assert_unverified()

    @unittest.skipUnless(os.name == 'nt', 'Windows share mode')
    def test_release_saved_handles_before_move_and_refresh(self):
        opened = []
        setter = self.ml.setPriority

        def writable():
            with self.saved.open('r+b'):
                opened.append(1)

        def move(*a):
            writable()
            return setter(*a)

        self.ops.refresh.side_effect = writable
        with patch.object(self.ml, 'setPriority', side_effect=move):
            self.prepare(True)()
        self.assertEqual(len(opened), 2)

    def test_restore_cannot_start_during_existing_rebuild(self):
        backup = self.prepare()()['backup_id']
        owner = priority.NativeRefreshWaitTests().owner(repeat=False)
        self.ops.wait_for_native_idle = owner.wait_for_native_idle
        with patch.object(self.ml, 'setPriority') as setter, self.assertRaisesRegex(RuntimeError, 'refresh'):
            self.change('restore_order', backup_id=backup)
        setter.assert_not_called()
        self.assertEqual(self.ml.order, ['B', 'A'])

    def test_managed_separator_honors_busy_gate_after_creation(self):
        self.ops.wait_for_native_idle = Mock(side_effect=RuntimeError('busy'))
        with patch.object(self.ml, 'setPriority') as setter, self.assertRaisesRegex(RuntimeError, 'busy'):
            self.change('create_separator', name='Group_separator', priority=0)
        setter.assert_not_called()

    def test_restore_busy_between_mod_setters_reports_exact_partial_effect(self):
        self.organizer.createMod('C')
        self.ml.active.add('C')
        self.ml.write_files()
        backup = self.prepare()()['backup_id']
        self.ml.order[:] = ['C', 'B', 'A']
        self.ml.write_files()
        original = self.ml.setPriority

        def stop(name, priority):
            value = original(name, priority)
            self.ops.wait_for_native_idle = Mock(side_effect=RuntimeError('interrupted'))
            return value

        with patch.object(self.ml, 'setPriority', side_effect=stop) as move, self.assertRaisesRegex(
                RuntimeError, 'interrupted') as caught:
            self.change('restore_order', backup_id=backup)
        move.assert_called_once()
        data = caught.exception.bridge_failure
        record = json.loads((self.backups / data['backup_id'] / 'error.json').read_bytes())['recovery_details']
        self.assertTrue(record['changes_may_have_occurred'])
        self.assertEqual(record['completed_steps'], [{'mod': 'A', 'priority': 0}])
        self.assertEqual(self.ml.order, ['A', 'C', 'B'])
        self.assert_unverified()
