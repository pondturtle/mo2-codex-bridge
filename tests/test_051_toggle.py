"""Mod deactivation must not certify absent plugins still listed on disk.

Disposable fixture only. The model follows MO2 2.5.2 modStatusChanged:
write plugins with the sole ESP unstarred before its origin disappears.
"""
import json
from unittest.mock import patch

import test_operation_fixes as base


class DisabledPluginPersistence(base.OperationFixture):
    plugin = 'Removed.esp'
    files = ('plugins.txt', 'loadorder.txt')

    def setUp(self):
        super().setUp()
        self.ml, self.pl = self.organizer.ml, self.organizer.pl
        self.profile = self.root / 'profiles' / 'Test'
        self.profile.parent.mkdir()
        (self.root / 'profile').rename(self.profile)
        self.ml.profile = self.pl.profile = self.profile
        self.organizer.profilePath = lambda: str(self.profile)
        self.registry['B'] = {self.plugin: dict(masters=['Master.esm'], master=False, light=False)}
        self.organizer.getFileOrigins = lambda n: ['Data'] if n == 'Master.esm' else [
            m for m in reversed(self.ml.order) if m in self.ml.active and n in self.registry.get(m, {})]
        self.organizer.resolvePath = lambda n: (
            str(self.provider_path(self.available[n]['origin'], n)) if n in self.available else '')
        self.refresh()
        self.pl.write_files()
        self.assertIn(self.plugin, self.pl.active)
        self.assertEqual(self.diff()['status'], 'match')
        self.original = self.saved()
        self.ops.refresh = self.retain

    def saved(self):
        return {key: (self.profile / key).read_bytes() for key in ('modlist.txt', *self.files)}

    def diff(self):
        return self.ops.dispatch('profile_state_diff', {})

    def retain(self):
        self.pl.active.remove(self.plugin)
        self.pl.write_files()
        self.retained = self.saved()
        self.refresh()

    def disable(self):
        with patch.object(self.ml, 'setActive', wraps=self.ml.setActive) as setter, \
                patch.object(self.pl, 'setState', wraps=self.pl.setState) as plugin_setter, \
                patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as save_signal:
            result = self.change('set_mod_active', mod='B', active=False)
            setter.assert_called_once_with('B', False)
            plugin_setter.assert_not_called()
            save_signal.assert_not_called()
        self.assertNotIn('B', self.ml.active)
        self.assertNotIn(self.plugin, self.pl.order)
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(result['verified_mod_files'], ['modlist.txt'])
        backup = self.ops.data / 'backups' / result['backup_id']
        for key, raw in self.original.items():
            self.assertEqual((backup / 'saved-profile' / key).read_bytes(), raw)
        self.assertEqual(json.loads((backup / 'result.json').read_bytes())['result'], result)
        return result

    def check_retained(self):
        report = self.diff()
        self.assertEqual(report['status'], 'different')
        self.assertEqual(report['files']['modlist.txt']['status'], 'match')
        for key in self.files:
            row = report['files'][key]
            self.assertEqual(row['status'], 'different')
            self.assertEqual(row['counts'], {'saved_only': 1})
            self.assertEqual(row['examples'][0]['name'], self.plugin)
        self.assertEqual(report['files']['plugins.txt']['examples'][0]['saved_state'], 'disabled')

    def check_claim(self, receipt):
        # A correct modlist save need not imply exact plugin membership.
        diff = self.diff()['files']
        claimed = set(receipt.get('verified_plugin_files', ()))
        self.assertEqual(claimed, {name for name in self.files if diff[name]['status'] == 'match'},
                         'Plugin verification must describe the final saved lists')
        self.assertIs(receipt['plugin_lists_verified'], claimed == set(self.files))
        if claimed:
            self.assertNotIn('residual_inactive_plugins', receipt)
        else:
            self.assertEqual(receipt['residual_inactive_plugins'], {'count': 1, 'examples': [self.plugin], 'omitted': 0})
            self.assertEqual(receipt['next_read_only_check'], {
                'action': 'profile_state_diff', 'params': {'expected_profile': 'Test', 'compact': True}})

    def test_retained_inactive_pair_is_not_exact_persistence(self):
        result = self.disable()
        self.check_retained()
        self.check_claim(result)

    def test_delayed_clean_save_can_follow_the_first_compatible_pair(self):
        polls = []

        def pump(check, timeout):
            self.assertGreater(timeout, 0)
            polls.append(check())
            if not polls[-1]:
                # One subsequent native event, only if verification kept waiting.
                self.pl.write_files()
                polls.append(check())
            return polls[-1]

        self.ops.wait_until = pump
        result = self.disable()
        self.assertEqual(polls, [False, True])
        self.assertEqual(self.diff()['status'], 'match')
        self.check_claim(result)

    def test_retained_pair_returning_after_clean_poll_invalidates_claim(self):
        def clean():
            self.retain()
            self.pl.write_files()

        def rewrite_after_poll(check, timeout):
            self.assertTrue(check())
            for key in self.files:
                (self.profile / key).write_bytes(self.retained[key])
            return True

        self.ops.refresh = clean
        self.ops.wait_until = rewrite_after_poll
        result = self.disable()
        self.check_retained()
        self.check_claim(result)

    def test_retained_pair_blocks_strict_consumers_until_native_resave(self):
        self.disable()
        self.check_retained()
        before = self.saved()
        args = {'action': 'rename_mod', 'mod': 'B', 'new_name': 'Disabled B'}
        order = list(self.pl.order)
        with patch.object(self.pl, 'setLoadOrder', wraps=self.pl.setLoadOrder) as setter:
            with self.assertRaisesRegex(ValueError, 'loadorder.txt differs') as rename:
                self.ops.dispatch('preview_mod_change', args)
            with self.assertRaisesRegex(RuntimeError, 'loadorder.txt differs') as unchanged:
                self.change('set_plugin_order', plugins=order)
            for caught in (rename, unchanged):
                self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            self.assertEqual(self.saved(), before)
            self.pl.write_files()  # Native writer after refresh, no unrelated ESP toggle.
            self.assertEqual(self.diff()['status'], 'match')
            self.assertTrue(self.ops.dispatch('preview_mod_change', args)['plan_token'])
            self.assertTrue(self.change('set_plugin_order', plugins=order)['no_op'])
            setter.assert_not_called()
        self.assertEqual(self.pl.order, order)
        self.assertEqual(self.pl.active, set(order))

    def test_clean_native_save_with_real_inactive_plugin_still_verifies(self):
        self.pl.active.remove('Child.esp')
        self.pl.refresh_indexes()
        self.pl.write_files()
        self.original = self.saved()

        def clean():
            self.retain()
            self.pl.write_files()

        self.ops.refresh = clean
        result = self.disable()
        self.assertIn('Child.esp', self.pl.order)
        self.assertNotIn('Child.esp', self.pl.active)
        self.assertEqual(self.diff()['status'], 'match')
        self.check_claim(result)

    def assert_partial(self, refresh):
        self.ops.refresh = refresh
        with self.assertRaises(RuntimeError) as caught:
            self.change('set_mod_active', mod='B', active=False)
        failure = caught.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])
        self.assertEqual(failure['recovery_details']['stage'], 'verify-mod-save')
        self.assertNotIn('B', self.ml.active)
        self.assertIn('Child.esp', self.pl.active)
        self.assertTrue((self.ops.data / 'backups' / failure['backup_id'] / 'error.json').is_file())

    def test_active_row_for_removed_plugin_remains_partial(self):
        self.assert_partial(self.refresh)  # No native save. The old row is still starred.

    def test_removed_row_in_loadorder_alone_remains_partial(self):
        def split():
            self.retain()
            self.pl.write_files()
            (self.profile / 'loadorder.txt').write_bytes(self.retained['loadorder.txt'])

        self.assert_partial(split)

    def test_new_unrelated_unavailable_pair_remains_partial(self):
        def unexpected():
            self.retain()
            for key in self.files:
                path = self.profile / key
                path.write_bytes(path.read_bytes() + b'Unexpected.esp\n')

        self.assert_partial(unexpected)

    def test_quiet_stale_polls_read_one_file_and_still_check_deadline(self):
        from mo2_codex_bridge import mod_persistence, profile_usage

        def pump(check, timeout):
            self.assertEqual(timeout, 5000)
            self.assertFalse(check())
            with patch.object(mod_persistence, 'observe_saved_lists',
                              wraps=mod_persistence.observe_saved_lists) as reads:
                for _ in range(10):
                    self.assertFalse(check())
                self.assertEqual([call.args[1] for call in reads.call_args_list], [('loadorder.txt',)] * 10)
            self.pl.write_files()
            return False

        self.ops.wait_until = pump
        with patch.object(profile_usage, '_save_watch', return_value=None):
            result = self.disable()
        self.assertTrue(result['plugin_lists_verified'])
        self.check_claim(result)

    def test_quiet_negative_probe_cannot_hide_a_late_saved_activation_change(self):
        def pump(check, timeout):
            self.assertFalse(check())
            path = self.profile / 'plugins.txt'
            path.write_bytes(path.read_bytes().replace(b'*Child.esp', b'Child.esp'))
            self.assertFalse(check())
            return False

        self.ops.wait_until = pump
        self.assert_partial(self.retain)

    def test_permission_revocation_after_stale_observation_stops_final_claim(self):
        def pump(check, timeout):
            self.assertFalse(check())
            self.enterContext(patch.object(self.ops, 'check_write_policy',
                                           side_effect=RuntimeError('permission revoked')))
            return False

        self.ops.wait_until = pump
        with patch.object(self.pl, 'setPriority') as setter:
            self.assert_partial(self.retain)
            setter.assert_not_called()

    def test_lock_acquired_after_stale_observation_stops_final_claim(self):
        def pump(check, timeout):
            self.assertFalse(check())
            live.return_value = ('Child.esp',)
            return False

        self.ops.wait_until = pump
        with patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()) as live:
            with self.assertRaises((ValueError, RuntimeError)) as caught:
                self.change('set_mod_active', mod='B', active=False)
            self.assertIn('lock', str(caught.exception).lower())
            self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
            self.assertNotIn('B', self.ml.active)

    def test_partial_pair_that_predates_toggle_still_blocks_exact_verification(self):
        def append_pair():
            for key in self.files:
                path = self.profile / key
                path.write_bytes(path.read_bytes() + b'AlreadyAbsent.esp\n')

        append_pair()
        self.original = self.saved()

        def refresh():
            self.refresh()
            self.pl.write_files()
            append_pair()

        self.ops.refresh = refresh
        result = self.disable()
        self.assertFalse(result['plugin_lists_verified'])
        self.assertEqual(result['residual_inactive_plugins'],
                         {'count': 1, 'examples': ['AlreadyAbsent.esp'], 'omitted': 0})

    def test_residual_sample_is_bounded_and_preserves_original_case(self):
        names = [self.plugin] + ['More%d.esp' % i for i in range(7)]
        for name in names[1:]:
            self.registry['B'][name] = self.registry['B'][self.plugin].copy()
        self.refresh()
        self.pl.write_files()
        self.original = self.saved()

        def retain_all():
            self.pl.active.difference_update(names)
            self.pl.write_files()
            self.refresh()

        self.ops.refresh = retain_all
        result = self.disable()
        self.assertEqual(result['verified_plugin_files'], [])
        self.assertEqual(result['residual_inactive_plugins'], {'count': 8, 'examples': names[:5], 'omitted': 3})

    def replay_receipt(self, *, compact):
        from mo2_codex_bridge import job_store

        params = dict(mod='B', active=False, expected_profile='Test',
                      expected_revision=self.ops.snapshot()['revision'])
        job = dict(job_id='sole-provider', action='set_mod_active', status='running', params=params)
        store = job_store.JobStore(self.ops.data)
        store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
        result = self.disable()
        job.update(status='done', result=result)
        if compact:
            # Retain exact backup bytes. Only the envelope forces compaction.
            job['padding'] = 'x' * job_store.RECEIPT_BYTES
        store.complete(job)
        self.assertTrue(job['receipt_recorded'])
        verdict = job_store.public_job(job)['completion']
        self.assertEqual((verdict['outcome'], verdict['saved']), ('partial', 'modlist_only'))
        reopened = job_store.JobStore(self.ops.data)
        replay = reopened.lookup(job['job_id'], job['action'], params)
        self.assertEqual(replay['completion'], verdict)
        self.assertEqual(bool(replay.get('receipt_compacted')), compact)
        saved = replay['result']
        self.assertTrue(saved['modlist_persisted'])
        self.assertFalse(saved['plugin_lists_verified'])
        self.assertEqual(saved['verified_plugin_files'], [])
        self.assertEqual(saved['residual_inactive_plugins']['count'], 1)
        self.assertEqual(saved['next_read_only_check'], result['next_read_only_check'])
        self.assertEqual(saved['backup_id'], result['backup_id'])
        if compact:
            self.assertEqual(saved['receipt_details']['file'], 'result.json')
        else:
            self.assertEqual(saved, result)

    def test_partial_receipt_after_restart(self):
        self.replay_receipt(compact=False)

    def test_partial_receipt_after_compaction_and_restart(self):
        self.replay_receipt(compact=True)

    def signal_after_removal(self, approved, saved):
        # Offline feasibility probe. No automatic repair is wired into the
        # product. All rows and provider choices in this fixture are known.
        from mo2_codex_bridge.persistence import PluginPersistence
        from mo2_codex_bridge.planned_profile_state import check_saved_plugins
        from mo2_codex_bridge.plugin_identity import plugin_filename_key

        self.assertEqual(self.original['plugins.txt'].count(b'*Removed.esp'), 1)
        self.assertEqual(check_saved_plugins(
            self.organizer, saved, approved['plugins'], allow_inactive_unavailable=True),
            {plugin_filename_key(self.plugin)})
        order = [row['name'] for row in approved['plugins']]
        states = {row['name']: row['active'] for row in approved['plugins']}
        self.assertEqual(order, ['Master.esm', 'Child.esp'])
        commit = PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until)

        def guard():
            self.ops._require_routine_profile_files(approved, saved)
            self.ops.check_write_policy()

        return commit.commit(order, states, before_write=guard, reuse_saved=True)

    def test_existing_native_save_signal_can_reconcile_without_toggling_an_esp(self):
        self.disable()
        self.check_retained()
        before = self.ops.snapshot()
        saved = self.saved()
        with patch.object(self.pl, 'setState', wraps=self.pl.setState) as toggle, \
                patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as signal:
            result = self.signal_after_removal(before, saved)
            signal.assert_called_once_with('Child.esp', 1)
            toggle.assert_not_called()
        self.assertTrue(result['persisted'])
        self.assertEqual(self.saved()['modlist.txt'], saved['modlist.txt'])
        self.assertEqual(self.ops.snapshot()['revision'], before['revision'])
        self.assertEqual(self.diff()['status'], 'match')

    def test_native_save_probe_preserves_a_competing_edit(self):
        self.disable()
        self.check_retained()
        before = self.ops.snapshot()
        saved = self.saved()
        rival = saved['plugins.txt'].replace(b'*Child.esp', b'Child.esp')
        self.assertNotEqual(rival, saved['plugins.txt'])
        (self.profile / 'plugins.txt').write_bytes(rival)
        with patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as signal:
            with self.assertRaisesRegex(RuntimeError, 'changed before the native write'):
                self.signal_after_removal(before, saved)
            signal.assert_not_called()
        self.assertEqual(self.saved(), {**saved, 'plugins.txt': rival})

    def test_native_save_probe_stops_on_revocation(self):
        self.disable()
        self.check_retained()
        before = self.ops.snapshot()
        saved = self.saved()
        with patch.object(self.pl, 'setPriority', wraps=self.pl.setPriority) as signal, \
                patch.object(self.ops, 'check_write_policy', side_effect=RuntimeError('permission revoked')):
            with self.assertRaisesRegex(RuntimeError, 'permission revoked'):
                self.signal_after_removal(before, saved)
            signal.assert_not_called()
        self.assertEqual(self.saved(), saved)
