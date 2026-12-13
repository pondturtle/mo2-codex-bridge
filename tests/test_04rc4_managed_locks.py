"""Exercise saved and unsaved locks through disposable native archive fixtures."""
import json
from types import SimpleNamespace
from unittest.mock import call, patch

import test_operation_fixes as fixtures
import test_staged_update_checkpoint as checkpoints
import test_staged_update_resume as resumes
from mo2_codex_bridge import managed_operations as managed, plugin_order_locks
from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.staged_recovery import RESUME_CLAIM


def spec(*, master=False):
    return {'masters': ['Master.esm'], 'master': master, 'light': False}


class ManagedLockTests(fixtures.OperationFixture):
    preview = resumes.StagedResumeTests.preview
    request = resumes.StagedResumeTests.request
    restart_receipts = resumes.StagedResumeTests.restart_receipts
    start_update = checkpoints.StagedUpdateCheckpointTests.start_update

    def setUp(self):
        super().setUp()
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.2')
        self.ml, self.pl = self.organizer.ml, self.organizer.pl
        self.profile = self.root / 'profile'
        self.saved = self.profile / 'lockedorder.txt'
        self.live = self.enterContext(patch.object(plugin_order_locks, 'live_locked_names', return_value=()))
        self.native_move = self.ml.setPriority
        self.move = self.enterContext(patch.object(self.ml, 'setPriority', wraps=self.native_move))
        self.toggle = self.enterContext(patch.object(self.ml, 'setActive', wraps=self.ml.setActive))
        self.native_order = self.pl.setLoadOrder
        self.reorder = self.enterContext(patch.object(self.pl, 'setLoadOrder', wraps=self.native_order))
        self.remove = self.enterContext(patch.object(self.ml, 'removeMod', wraps=self.ml.removeMod))
        self.new_specs = {'New.esm': spec(master=True)}
        self.write_fixture_archive()

    def assert_no_changes_to_plugins(self, before):
        self.move.assert_not_called()
        self.toggle.assert_not_called()
        self.reorder.assert_not_called()
        self.remove.assert_not_called()
        self.assertEqual(self.plugin_lists(), before)

    def plugin_lists(self):
        return [(self.profile / name).read_bytes() for name in ('plugins.txt', 'loadorder.txt')]

    def failure(self, caught, *, partial, reason='native_plugin_order_locked'):
        failure = caught.exception.bridge_failure
        self.assertEqual(failure['reason'], reason)
        self.assertIs(failure['changes_may_have_occurred'], partial)
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])
        folder = self.ops.data / 'backups' / failure['backup_id']
        stored = json.loads((folder / 'error.json').read_bytes())
        self.assertEqual(stored['recovery_details'], failure['recovery_details'])
        return folder

    def test_install_keeps_disabled_stage_before_priority_or_activation(self):
        self.saved.write_bytes(b'CHILD.ESP|1\r\n')
        before = self.plugin_lists()
        with self.assertRaises(ValueError) as caught:
            self.install_change(active=True, priority=0)
        self.failure(caught, partial=True)
        self.assert_no_changes_to_plugins(before)
        self.assertEqual(len(self.install_calls), 1)
        self.assertFalse(self.ops.is_active('New version'))
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
        self.assertEqual(self.saved.read_bytes(), b'CHILD.ESP|1\r\n')

    def test_lost_live_model_blocks_activation_but_not_disabled_staging(self):
        self.live.side_effect = RuntimeError('No verified lock model')
        before = self.plugin_lists()
        with self.assertRaises(ValueError) as caught:
            self.install_change(active=True)
        self.failure(caught, partial=True, reason='native_plugin_order_locks_unverified')
        result = self.change('install_archive', archive=str(self.archive), name='Disabled', active=False)
        self.assertTrue(result['installed'])
        self.assertFalse(result['active'])
        self.assert_no_changes_to_plugins(before)

    def test_below_lock_insertion_persists_with_both_lock_sources(self):
        self.registry['A']['Early.esp'] = spec(master=True)
        self.refresh()
        self.pl.write_files()
        self.saved.write_bytes(b'Early.esp|1\n')
        self.live.return_value = ('Early.esp',)
        result = self.install_change(active=True)
        self.assertTrue(result['active'])
        self.assertEqual(self.pl.loadOrder('Early.esp'), 1)
        self.assertEqual(self.pl.loadOrder('New.esm'), 2)
        self.assertIn(b'*New.esm', self.plugin_lists()[0])
        self.assertEqual(self.saved.read_bytes(), b'Early.esp|1\n')

    def test_new_unsaved_lock_after_priority_stops_before_enable(self):
        def lock_after_move(*args):
            result = self.native_move(*args)
            self.live.return_value = ('Child.esp',)
            return result
        self.move.side_effect = lock_after_move
        with self.assertRaises(ValueError) as caught:
            self.install_change(active=True, priority=0)
        self.failure(caught, partial=True)
        self.move.assert_called_once_with('New version', 0)
        self.toggle.assert_not_called()
        self.assertFalse(self.ops.is_active('New version'))

    def test_lock_after_native_refresh_prevents_corrective_order(self):
        self.new_specs = {'Fresh.esp': spec()}
        self.write_fixture_archive()
        save = managed.write_json
        def record_then_lock(path, data):
            save(path, data)
            if path.name == 'activation-order-plan.json':
                self.saved.write_bytes(b'Child.esp|1\n')
        with (patch.object(managed, 'write_json', side_effect=record_then_lock),
              self.assertRaises(ValueError) as caught):
            self.install_change(active=True)
        folder = self.failure(caught, partial=True)
        self.toggle.assert_called_once_with('New version', True)
        self.reorder.assert_not_called()
        self.assertEqual(self.pl.order, ['Master.esm', 'Child.esp', 'Fresh.esp'])
        plan = json.loads((folder / 'activation-order-plan.json').read_bytes())
        self.assertEqual(plan['order'], ['Master.esm', 'Fresh.esp', 'Child.esp'])

    def test_lock_after_corrective_setter_blocks_stale_index_commit(self):
        self.new_specs = {'Fresh.esp': spec()}
        self.write_fixture_archive()
        before = self.plugin_lists()

        def reorder_then_lock(order):
            self.native_order(order)
            self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
            self.live.return_value = ('Child.esp',)

        self.reorder.side_effect = reorder_then_lock
        with self.assertRaises(ValueError) as caught:
            self.install_change(active=True)
        self.failure(caught, partial=True)
        self.reorder.assert_called_once_with(['Master.esm', 'Fresh.esp', 'Child.esp'])
        self.assertEqual(self.pl.commit_calls, [])
        self.assertEqual(self.plugin_lists(), before)
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)

    def test_corrective_move_of_observed_inactive_plugin_preserves_new_lock(self):
        self.new_specs = {'Fresh.esp': spec()}
        self.write_fixture_archive()

        def native_refresh():
            self.refresh()
            if 'Fresh.esp' in self.pl.order:
                self.pl.active.discard('Fresh.esp')
                self.pl.refresh_indexes()
                self.live.return_value = ('Child.esp',)

        self.ops.refresh = native_refresh
        result = self.install_change(active=True)
        self.assertTrue(result['active'])
        self.reorder.assert_called_once_with(['Master.esm', 'Fresh.esp', 'Child.esp'])
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
        self.assertEqual(self.pl.loadOrder('Fresh.esp'), -1)
        self.assertNotIn(b'*Fresh.esp', self.plugin_lists()[0])

    def test_prior_lock_lost_during_native_activation_reports_partial(self):
        self.live.return_value = ('Child.esp',)
        self.new_specs = {}
        self.write_fixture_archive()

        def native_refresh():
            self.refresh()
            if 'New version' in self.ml.active:
                self.live.return_value = ()

        self.ops.refresh = native_refresh
        with self.assertRaises(ValueError) as caught:
            self.install_change(active=True)
        self.failure(caught, partial=True, reason='native_plugin_order_locks_unverified')
        self.toggle.assert_called_once_with('New version', True)
        self.assertTrue(self.ops.is_active('New version'))

    def test_locked_plugin_kept_visible_and_active_across_provider_change(self):
        self.saved.write_bytes(b'Child.esp|1\n')
        self.live.return_value = ('Child.esp',)
        self.new_specs = {'Child.esp': spec()}
        self.write_fixture_archive()
        before = self.plugin_lists()
        result = self.change('update_archive', archive=str(self.archive), name='Updated',
                             mod='A', activate_update=True)
        self.assertTrue(result['update_activated'])
        self.assertEqual(self.toggle.call_args_list, [call('Updated', True), call('A', False)])
        self.assertEqual(self.pl.origin('Child.esp'), 'Updated')
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
        self.assertEqual(self.plugin_lists(), before)
        self.assertEqual(self.saved.read_bytes(), b'Child.esp|1\n')

    def update_with_master_change(self, *, previous_master):
        # Both-enabled uses the previous provider. When Child is ordinary,
        # Fresh is inserted before it. When Child is a master, it stays first.
        self.registry['A']['Child.esp'] = spec(master=previous_master)
        self.registry['A']['Tail.esp'] = spec()
        self.refresh()
        self.pl.write_files()
        self.new_specs = {'Child.esp': spec(master=not previous_master),
                          'Tail.esp': spec(), 'Fresh.esp': spec()}
        self.write_fixture_archive()
        return self.change('update_archive', archive=str(self.archive), name='Updated',
                           mod='A', activate_update=True)

    def assert_blocked_update(self, *, previous_master):
        self.live.return_value = ('Child.esp',)
        with self.assertRaises(ValueError) as caught:
            self.update_with_master_change(previous_master=previous_master)
        folder = self.failure(caught, partial=True)
        self.assertEqual(json.loads((folder / 'staged-update.json').read_bytes())['phase'], 'verified')
        self.move.assert_not_called()
        self.toggle.assert_not_called()
        self.reorder.assert_not_called()
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('Updated'))

    def test_intermediate_shift_refused_even_when_final_order_safe(self):
        self.assert_blocked_update(previous_master=False)

    def test_final_shift_refused_even_when_intermediate_order_safe(self):
        self.assert_blocked_update(previous_master=True)

    def test_lock_during_intermediate_save_preserves_both_active_providers(self):
        wait = self.ops.wait_until
        def wait_then_lock(*args):
            result = wait(*args)
            if {'A', 'Updated'} <= self.ml.active:
                self.live.return_value = ('Child.esp',)
            return result
        self.ops.wait_until = wait_then_lock
        with self.assertRaises(ValueError) as caught:
            self.update_with_master_change(previous_master=True)
        self.failure(caught, partial=True)
        self.assertEqual(self.toggle.call_args_list, [call('Updated', True)])
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
        self.assertTrue({'A', 'Updated'} <= self.ml.active)
        details = caught.exception.bridge_failure['recovery_details']
        self.assertTrue(details['observed_activation']['original']['active'])
        self.assertTrue(details['observed_activation']['replacement']['active'])

    def test_preclaim_lock_refusal_keeps_one_verified_stage_resumable(self):
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        self.live.return_value = ('Child.esp',)
        before = self.plugin_lists()
        with self.assertRaises(ValueError) as caught:
            self.start_update(activate=True)
        stage = self.failure(caught, partial=True)
        original = (stage / 'staged-update.json').read_bytes()
        self.restart_receipts()
        preview = self.preview()
        self.assertEqual(preview['status'], 'verified_stage')
        with self.assertRaises(ValueError) as resume:
            self.request(preview)
        self.failure(resume, partial=False)
        self.assert_no_changes_to_plugins(before)
        self.assertFalse((stage / RESUME_CLAIM).exists())
        self.assertEqual((stage / 'staged-update.json').read_bytes(), original)
        self.assertTrue(self.ops.is_active('B'))
        self.assertFalse(self.ops.is_active('Replacement'))
        self.live.return_value = ()
        resumed = self.request(self.preview(), request_id='resume-after-unlock')
        self.assertTrue(resumed['resumed'])
        self.assertEqual(len(self.install_calls), 1)
        self.assertEqual(self.toggle.call_args_list, [call('Replacement', True), call('B', False)])
        self.assertEqual(self.pl.loadOrder('New.esm'), 1)

    def test_remove_locked_provider_refused_before_native_removal(self):
        folder, _ = self.make_disposable()
        self.toggle.reset_mock()
        self.saved.write_bytes(b'Owned.esp|2\n')
        before = self.plugin_lists()
        with self.assertRaises(ValueError) as caught:
            self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)
        self.failure(caught, partial=False)
        self.assert_no_changes_to_plugins(before)
        self.assertTrue((folder / 'Owned.esp').is_file())

    def test_new_lock_after_target_verification_blocks_earlier_removal(self):
        folder, _ = self.make_disposable()
        self.toggle.reset_mock()
        self.pl.order = ['Master.esm', 'Owned.esp', 'Child.esp']
        self.pl.refresh_indexes()
        self.pl.write_files()
        before = self.plugin_lists()
        run = self.ops.archive_verifier.run
        def verify_then_lock(*args, **kwargs):
            result = run(*args, **kwargs)
            self.live.return_value = ('Child.esp',)
            return result
        with (patch.object(self.ops.archive_verifier, 'run', side_effect=verify_then_lock),
              self.assertRaises(ValueError) as caught):
            self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)
        self.failure(caught, partial=False)
        self.assert_no_changes_to_plugins(before)
        self.assertTrue((folder / 'Owned.esp').is_file())

    def test_remove_below_lock_preserves_saved_and_live_index(self):
        folder, original = self.make_disposable()
        self.live.return_value = ('Child.esp',)
        result = self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)
        self.assertTrue(result['removed'])
        self.assertFalse(folder.exists())
        self.assertEqual(self.pl.loadOrder('Child.esp'), 1)
        for name, data in original.items():
            self.assertEqual((self.profile / name).read_bytes(), data)
