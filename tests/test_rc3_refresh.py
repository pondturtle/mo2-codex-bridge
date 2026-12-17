"""Exercise the actual bridge event-loop adapter with the real install dispatcher."""
import json
from unittest.mock import patch
import unittest

import test_operation_fixes as fixtures
import test_priority_index_refresh as waits


class InstallRefresh(unittest.TestCase):
    def setUp(self):
        self.case = f = fixtures.OperationFixture()
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        self.owner = waits.NativeRefreshWaitTests().owner(repeat=False)
        self.api = api = self.owner.organizer
        api.refreshing = None
        self.lists = []
        self.after = lambda: None
        self.kind = 'install'
        self.announcements = []
        self.moves = []
        f.ops.wait_for_native_idle = self.owner.wait_for_native_idle
        f.ops.refresh = self.owner.refresh_sync
        native = f.organizer.ml.setActive
        finish = api.finish

        def activate(name, flag):
            self.moves.append((name, flag, list(self.lists)))
            return native(name, flag)

        def finish_refresh():
            generation = api.refreshing
            finish()  # native callbacks have fired but refreshLists has not
            self.assertTrue(self.owner._refresh_pending)
            self.lists.append(generation)
            f.refresh()
            if generation in ('older', 'install'):
                self.announcements.append('New version')
            self.after()

        def during_install(name):
            # A foreign rebuild can start inside a modal installer. Core
            # drops the new request but still emits the install notification.
            if self.kind == 'older':
                api.refreshing = 'older'
                api.refresh(True)
            elif self.kind == 'already-finished':
                self.lists.append('install')
                f.refresh()
            else:
                api.refreshing = 'install'

        api.finish = finish_refresh
        f.install_hook = during_install
        f.organizer.ml.setActive = activate

    def failure(self, **kwargs):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.case.install_change(**kwargs)
        error = caught.exception.bridge_failure
        self.assertTrue(error['changes_may_have_occurred'])
        record = self.case.ops.data / 'backups' / error['backup_id'] / 'error.json'
        self.assertEqual(json.loads(record.read_bytes())['recovery_details'], error['recovery_details'])
        self.assertEqual(len(self.case.install_calls), 1)
        self.assertFalse(self.moves)
        self.assertFalse(self.owner._refresh_pending)
        return error

    def test_return_busy_passive_install_joins_and_reuses_saved_evidence(self):
        with patch.object(self.case.organizer.pl, 'setPriority', side_effect=AssertionError('unexpected save')):
            result = self.case.install_change(active=False)
        self.assertTrue(result['payload_verified'] and result['persisted'])
        self.assertFalse(result['active'])
        self.assertEqual(self.lists, ['install'])
        self.assertFalse(any(row[0] == 'requested' for row in self.api.history))

    def test_native_idle_after_install_is_not_an_error(self):
        self.kind = 'already-finished'
        self.assertTrue(self.case.install_change(active=False)['persisted'])
        self.assertEqual(self.api.history, [])

    def test_foreign_completion_cannot_authorize_activation(self):
        self.kind = 'older'
        self.assertTrue(self.case.install_change(active=True)['active'])
        self.assertEqual(self.announcements, ['New version'])
        self.assertEqual(self.moves, [('New version', True, ['older', 'requested'])])
        self.assertEqual(self.lists, ['older', 'requested', 'requested'])
        self.assertEqual(len(self.case.install_calls), 1)

    def test_lost_native_notification_is_partial(self):
        self.api.finish = lambda: None
        error = self.failure(active=True)
        self.assertEqual(error['recovery_details']['stage'], 'wait-for-install-refresh')
        self.assertEqual(error['reason'], 'install_refresh_unconfirmed')
        self.assertIn('mo2_job', error['next_step'])

    def test_lost_guarded_rebuild_is_distinct(self):
        def stop():
            self.api.finish = lambda: None
        self.after = stop
        error = self.failure(active=True)
        self.assertEqual(error['recovery_details']['stage'], 'rebuild-after-install')
        self.assertEqual(error['refresh_phase'], 'completion')

    def test_chained_refresh_in_first_wait_blocks_another_request(self):
        self.after = lambda: setattr(self.api, 'refreshing', 'chain')
        error = self.failure(active=True)
        self.assertEqual(error['recovery_details']['stage'], 'wait-for-install-refresh')
        self.assertEqual(self.api.history, [('finished', 'install')])

    def test_chained_refresh_after_requested_rebuild_is_distinct(self):
        self.after = lambda: setattr(self.api, 'refreshing', 'chain') if len(self.lists) == 2 else None
        error = self.failure(active=True)
        self.assertEqual(error['refresh_phase'], 'after_completion')
        self.assertEqual(error['recovery_details']['stage'], 'rebuild-after-install')

    def test_guarded_refresh_refuses_before_submitting_if_busy(self):
        def start_other():
            original = self.case.ops.refresh
            def race():
                self.api.refreshing = 'other'
                original()
            self.case.ops.refresh = race
        self.after = start_other
        error = self.failure(active=True)
        self.assertEqual(error['refresh_phase'], 'before_request')
        self.assertEqual(self.lists, ['install'])

    def test_late_saved_mod_edit_cannot_be_overwritten_by_fallback(self):
        target = self.case.root / 'profile' / 'modlist.txt'
        self.after = lambda: target.write_bytes(b'-Unrelated\n')
        error = self.failure(active=True)
        self.assertEqual(error['recovery_details']['stage'], 'verify-install-refresh')
        self.assertEqual(target.read_bytes(), b'-Unrelated\n')
        self.assertEqual(self.lists, ['install'])

    def test_late_tool_prevents_rebuild(self):
        self.after = lambda: self.case.ops.running.add('Fixture')
        self.failure(active=True)
        self.assertEqual(self.lists, ['install'])

    def test_late_revocation_prevents_rebuild(self):
        def revoke():
            raise ValueError('permission revoked')
        self.after = lambda: setattr(self.case.ops, 'write_policy_guard', revoke)
        error = self.failure(active=True)
        self.assertIn('revoked', error['message'])
        self.assertEqual(self.lists, ['install'])

    def test_superseded_profile_prevents_rebuild(self):
        self.after = lambda: setattr(self.case.organizer, 'profileName', lambda: 'Other')
        self.failure(active=True)
        self.assertEqual(self.lists, ['install'])

    def test_saved_plugin_drift_before_fallback_blocks_refresh(self):
        plugins = self.case.root / 'profile' / 'plugins.txt'
        self.after = lambda: plugins.write_bytes(b'Child.esp\n')
        error = self.failure(active=True)
        self.assertEqual(error['reason'], 'saved_plugin_choices_changed')
        self.assertEqual(self.lists, ['install'])

    def primary_only(self):
        f = self.case
        f.registry['A'].clear()
        (f.root / 'mods/A/Child.esp').unlink()
        f.refresh()
        f.organizer.pl.write_files()
        self.assertEqual(f.organizer.pl.order, ['Master.esm'])

    def test_return_busy_anchorless_zip(self):
        self.primary_only()
        self.assertTrue(self.case.install_change(active=False)['persisted'])
        self.assertEqual(self.lists, ['install'])

    def test_return_busy_anchorless_update(self):
        self.primary_only()
        result = self.case.change('update_archive', archive=str(self.case.archive), mod='B', name='Stage')
        self.assertTrue(result['previous_mod_active'] and result['payload_verified'] and result['persisted'])
        self.assertFalse(result['update_activated'])
        self.assertEqual(self.lists, ['install'])

    def mapped(self, approved):
        from test_05rc2_install import PayloadApprovalTests
        PayloadApprovalTests.fomod(self.case)
        return PayloadApprovalTests.run_active(self.case, True, acknowledge_unverified_payload=approved)

    def test_return_busy_mapped_refusal_is_the_exact_policy_decision(self):
        with self.assertRaises(ValueError) as caught:
            self.mapped(False)
        self.assertEqual(caught.exception.bridge_failure['reason'], 'unverified_payload_approval_required')
        self.assertEqual(self.lists, ['install', 'requested'])
        self.assertTrue(self.case.ops.is_active('B'))
        self.assertFalse(self.moves)

    def test_return_busy_mapped_approval_rechecks_both_providers(self):
        result = self.mapped(True)
        self.assertTrue(result['update_activated'] and result['unverified_payload_acknowledged'])
        self.assertFalse(result['payload_verified'] or result['previous_mod_active'])
        self.assertEqual([x[:2] for x in self.moves], [('Stage', True), ('B', False)])
        self.assertEqual(len(self.case.install_calls), 1)

    def test_compact_guards_do_not_drop_approved_source_or_change_revision(self):
        ops = self.case.ops
        with patch.object(ops, 'snapshot', wraps=ops.snapshot) as snap:
            result = self.case.install_change(active=True, priority=0)
        self.assertTrue(result['persisted'] and result['active'] and result['payload_verified'])
        self.assertGreater(sum(c.kwargs.get('include_version_notices') is False for c in snap.call_args_list), 4)
        self.assertEqual(ops.snapshot()['revision'], ops.snapshot(include_version_notices=False)['revision'])

    def test_return_busy_with_unknown_existing_mod_refuses_before_refresh(self):
        ml = self.case.organizer.ml
        self.after = lambda: ml.order.append('Unresolved')
        error = self.failure(active=True)
        self.assertIn('Inventory incomplete', error['message'])
        self.assertEqual(self.lists, ['install'])
