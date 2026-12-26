"""Public dispatch boundaries. No new runtime module is imported by the control tests."""
import json
import os
import unittest
from unittest.mock import patch

import test_bridge
import test_operation_fixes as base


class ToggleDispatch(base.OperationFixture):
    def setUp(self):
        super().setUp()
        self.ml, self.pl = self.organizer.ml, self.organizer.pl
        self.ml.active.remove('B')
        self.ml.write_files()
        self.organizer.getFileOrigins = lambda n: ['Data'] if n == 'Master.esm' else [
            m for m in reversed(self.ml.order) if m in self.ml.active and n in self.registry.get(m, {})]
        self.organizer.resolvePath = lambda n: (
            str(self.provider_path(self.available[n]['origin'], n)) if n in self.available else '')
        self.ops.refresh = self.save
        self.backups = self.ops.data / 'backups'
        self.folder = self.root / 'profile'

    def save(self):
        self.refresh()
        self.pl.write_files()

    def add(self, name='New.esp', masters=('Child.esp',), **extra):
        spec = dict(masters=list(masters), master=False, light=False)
        spec.update(extra)
        self.registry.setdefault('B', {})[name] = spec
        path = self.provider_path('B', name)
        path.write_bytes(base.plugin_bytes(**spec))
        return path

    def preview(self, **args):
        return self.ops.dispatch('preview_mod_change', {
            'action': 'set_mod_active', 'mod': 'B', 'active': True, **args})

    def toggle(self, **params):
        return self.change('set_mod_active', **{'mod': 'B', 'active': True, **params})

    def test_preview_and_round_trip_sole_winner_then_check_both_lists(self):
        self.add()
        with patch.object(self.ml, 'setActive') as setter:
            # Start on a whole second so this is the exact 600 s control.
            with patch('mo2_codex_bridge.mod_change_previews.time', monotonic=lambda: 10):
                plan = self.preview()
            setter.assert_not_called()
        self.assertEqual(plan['added_plugins'], ['New.esp'])
        self.assertEqual(plan['required_masters'], ['Child.esp'])
        self.assertEqual(plan['expires_in_seconds'], 600)
        self.assertNotIn('header_sha256', json.dumps(plan))
        self.assertFalse(self.backups.exists())
        original = {key: (self.folder/key).read_bytes() for key in ('modlist.txt', 'plugins.txt', 'loadorder.txt')}
        with patch('mo2_codex_bridge.mod_change_previews.time', monotonic=lambda: 11):
            receipt = self.toggle(plan_token=plan['plan_token'])
        self.assertEqual(receipt['verified_plugin_files'], ['plugins.txt', 'loadorder.txt'])
        saved = self.backups / receipt['backup_id'] / 'saved-profile'
        self.assertEqual(original, {key: (saved/key).read_bytes() for key in original})
        self.assertIn('New.esp', self.pl.active)
        self.assertIn(b'*New.esp', (self.folder/'plugins.txt').read_bytes())
        with self.assertRaisesRegex(ValueError, 'active dependent'):
            self.toggle(mod='A', active=False)
        self.assertEqual(self.preview(active=False)['removed_plugins'], ['New.esp'])
        self.toggle(active=False)
        self.assertNotIn('New.esp', self.pl.order)
        self.assertEqual(original, {key: (self.folder/key).read_bytes() for key in original})

    def test_fallback_is_proved_on_each_side(self):
        self.add('Child.esp', masters=('Master.esm',), light=True)
        plan = self.preview()
        self.assertEqual(plan['changed_providers'][0]['from'], 'A')
        self.assertEqual(plan['providers'][0]['winner'], 'B')
        self.assertEqual(plan['providers'][0]['alternatives'], ['A'])
        self.toggle()
        self.assertEqual(self.pl.origin('Child.esp'), 'B')
        self.assertTrue(self.pl.isLightFlagged('Child.esp'))
        self.assertEqual(self.preview(active=False)['changed_providers'][0]['to'], 'A')
        self.toggle(active=False)
        self.assertEqual(self.pl.origin('Child.esp'), 'A')
        self.assertFalse(self.pl.isLightFlagged('Child.esp'))

    def test_preview_and_ordinary_request_both_refuse_broken_dependency_without_backup(self):
        self.add(masters=('Ghost.esm',))
        with patch.object(self.ml, 'setActive') as setter:
            for fn in (self.preview, self.toggle):
                with self.subTest(fn=fn.__name__), self.assertRaisesRegex(ValueError, 'Ghost.esm') as caught:
                    fn()
                self.assertFalse(caught.exception.bridge_failure['changes_may_have_occurred'])
            setter.assert_not_called()
        self.assertFalse(self.backups.exists())

    def test_preview_without_permission_then_denial_before_setter(self):
        self.ops.write_policy_guard = lambda: (_ for _ in ()).throw(ValueError('revoked'))
        plan = self.preview()
        with patch.object(self.ml, 'setActive') as setter, self.assertRaisesRegex(ValueError, 'revoked'):
            self.toggle(plan_token=plan['plan_token'])
        setter.assert_not_called()

    def test_noop_is_bound_and_never_uses_backup(self):
        plan = self.preview(active=False)
        self.assertTrue(plan['no_op'])
        with patch.object(self.ml, 'setActive') as setter:
            result = self.toggle(active=False, plan_token=plan['plan_token'])
            self.assertTrue(result['no_op'])
            with self.assertRaises(ValueError):
                self.toggle(plan_token=plan['plan_token'])
            setter.assert_not_called()
        self.assertFalse(self.backups.exists())

    def test_header_changed_with_same_size_and_timestamp_invalidates_approval(self):
        path = self.add()
        plan = self.preview()
        prior = path.stat()
        self.add(light=True)
        os.utime(path, ns=(prior.st_atime_ns, prior.st_mtime_ns))
        self.assertEqual(prior.st_size, path.stat().st_size)
        self.assertEqual(self.ops.snapshot()['revision'], plan['expected_revision'])
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.toggle(plan_token=plan['plan_token'])
        self.assertFalse(self.backups.exists())

    def test_header_change_after_recovery_precedes_setter(self):
        self.add()
        self.ops.link_job_backup = lambda _: self.add(light=True)
        with patch.object(self.ml, 'setActive') as setter, self.assertRaisesRegex(ValueError, 'evidence changed') as error:
            self.toggle()
        setter.assert_not_called()
        fail = error.exception.bridge_failure
        self.assertFalse(fail['changes_may_have_occurred'])
        self.assertTrue((self.backups / fail['backup_id'] / 'before.json').is_file())

    def test_token_binds_saved_bytes_even_when_only_comments_differ(self):
        token = self.preview()['plan_token']
        path = self.folder/'plugins.txt'
        path.write_bytes(b'# external\n' + path.read_bytes())
        with self.assertRaisesRegex(ValueError, 'stale'):
            self.toggle(plan_token=token)
        self.assertFalse(self.backups.exists())

    def test_approval_expires_during_backup(self):
        with patch('mo2_codex_bridge.mod_change_previews.time.monotonic',return_value=10) as clock:
            token = self.preview()['plan_token']
            self.ops.link_job_backup = lambda _: setattr(clock, 'return_value', 610)
            with self.assertRaisesRegex(ValueError, 'expired') as error:
                self.toggle(plan_token=token)
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('B', self.ml.active)

    def test_refresh_guard_refuses_late_change_without_touching_native_state(self):
        checks = []
        def idle(*, wait=True):
            checks.append(wait)
            if len(checks) == 2:
                raise RuntimeError('refresh intervened')
        self.ops.wait_for_native_idle = idle
        with patch.object(self.ml, 'setActive') as setter, self.assertRaisesRegex(RuntimeError,'refresh intervened'):
            self.toggle()
        self.assertEqual(checks, [False,False])
        setter.assert_not_called()

    def test_no_refresh_or_write_after_revocation(self):
        def revoke(*args):
            raise RuntimeError('revoked')
        def change_policy(path):
            self.ops.write_policy_guard = revoke
        self.ops.link_job_backup = change_policy
        with patch.object(self.ml, 'setActive') as setter, self.assertRaisesRegex(RuntimeError,'revoked') as err:
            self.toggle()
        setter.assert_not_called()
        self.assertFalse(err.exception.bridge_failure['changes_may_have_occurred'])

    def test_new_native_lock_before_setter_cannot_be_ignored(self):
        with patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()) as live:
            self.ops.link_job_backup = lambda _: setattr(live, 'return_value', ('Child.esp',))
            with patch.object(self.ml, 'setActive') as setter, self.assertRaises(ValueError):
                self.toggle()
            setter.assert_not_called()

    def partial(self, change):
        def refresh():
            self.save()
            change()
        self.ops.refresh = refresh
        with patch.object(self.ml, 'setActive', wraps=self.ml.setActive) as setter:
            with self.assertRaises((ValueError,RuntimeError)) as caught:
                self.toggle()
            setter.assert_called_once_with('B', True)
        fail = caught.exception.bridge_failure
        self.assertTrue(fail['changes_may_have_occurred'])
        self.assertIn('B', self.ml.active)
        self.assertFalse(fail['recovery_details']['automatic_rollback_attempted'])
        folder = self.backups / fail['backup_id']
        self.assertTrue((folder/'error.json').is_file())
        self.assertTrue((folder/'saved-profile/plugins.txt').is_file())

    def test_asset_only_saved_activation_loss_is_partial(self):
        self.partial(lambda: (self.folder/'plugins.txt').write_bytes(b'Child.esp\n'))

    def test_asset_only_saved_order_change_is_partial(self):
        self.partial(lambda: (self.folder/'loadorder.txt').write_bytes(b'Child.esp\nMaster.esm\n'))

    def test_unrelated_saved_inactive_row_is_partial(self):
        def append():
            for n in ('plugins.txt', 'loadorder.txt'):
                with (self.folder/n).open('ab') as out:
                    out.write(b'NewUnexpected.esp\n')
        self.partial(append)

    def test_consistent_but_unexpected_live_and_saved_choice_is_partial(self):
        def lose():
            self.pl.active.remove('Child.esp')
            self.pl.refresh_indexes()
            self.pl.write_files()
        self.partial(lose)

    def test_unexpected_provider_is_partial_despite_matching_state(self):
        self.add('Child.esp', masters=('Master.esm',))
        self.partial(lambda: self.available['Child.esp'].update(origin='A'))

    def test_native_unstarred_removed_row_is_allowed(self):
        self.add()
        self.toggle()
        def retain():
            self.pl.active.remove('New.esp')
            self.pl.write_files()
            self.refresh()
        self.ops.refresh = retain
        self.assertTrue(self.toggle(active=False)['modlist_persisted'])
        self.assertIn(b'\nNew.esp', (self.folder/'plugins.txt').read_bytes())
        self.assertNotIn('New.esp', self.pl.order)

    def test_delayed_plugin_save_is_verified_after_wait(self):
        self.add()
        self.ops.refresh = self.refresh
        def delayed(check, timeout):
            self.assertFalse(check())
            self.pl.write_files()
            return check()
        self.ops.wait_until = delayed
        self.toggle()
        self.assertIn(b'*New.esp', (self.folder/'plugins.txt').read_bytes())

    def test_late_external_plugin_edit_after_successful_poll(self):
        def overwrite(check, timeout):
            self.assertTrue(check())
            (self.folder/'plugins.txt').write_bytes(b'Child.esp')
            return True
        self.ops.wait_until = overwrite
        self.partial(lambda: None)

    def concurrent_header_edit(self, at):
        from mo2_codex_bridge import prospective_plugins as proof
        from contextlib import contextmanager
        first = self.add('First.esp')
        self.add('Second.esp')
        original = first.read_bytes()
        reader = proof._stable_read
        opened, probes = set(), []

        @contextmanager
        def observed(path, limit):
            with reader(path, limit) as data:
                opened.add(path)
                try:
                    if path.name == 'Second.esp':
                        probes.append(first in opened)
                        if len(probes) == at and os.name == 'nt':
                            with self.assertRaises(PermissionError):
                                first.write_bytes(base.plugin_bytes(masters=['Missing.esm']))
                    yield data
                finally:
                    opened.remove(path)

        def refresh():
            self.assertFalse(opened)
            self.save()

        self.ops.refresh = refresh
        with patch.object(proof, '_stable_read', observed):
            receipt = self.toggle()
        self.assertTrue(receipt['modlist_persisted'])
        self.assertEqual(probes, [False, True, True])
        self.assertFalse(opened)
        self.assertEqual(first.read_bytes(), original)
        first.write_bytes(original)

    def test_first_plugin_stays_pinned_during_prewrite_scan(self):
        self.concurrent_header_edit(2)

    def test_first_plugin_stays_pinned_during_final_scan(self):
        self.concurrent_header_edit(3)

    def test_native_idle_proof_after_setter_and_after_refresh(self):
        checks = []
        self.ops.wait_for_native_idle = lambda wait=True: checks.append(wait)
        self.assertTrue(self.toggle()['modlist_persisted'])
        self.assertEqual(checks, [False, False, True, True, False])

    def test_final_idle_loss_retains_recovery_without_retry_and_releases_plugin(self):
        path = self.add()
        checks = []

        def idle(wait=True):
            checks.append(wait)
            if len(checks) == 5:
                raise RuntimeError('busy during proof')

        self.ops.wait_for_native_idle = idle
        self.partial(lambda: None)
        self.assertEqual(checks, [False, False, True, True, False])
        path.write_bytes(path.read_bytes())

    def test_resolved_but_unchanged_native_mod_is_not_a_success(self):
        with patch.object(self.ml, 'setActive', return_value=True) as setter, self.assertRaisesRegex(
                RuntimeError, 'Observed mod order or enabled states') as err:
            self.toggle()
        setter.assert_called_once_with('B', True)
        self.assertTrue(err.exception.bridge_failure['changes_may_have_occurred'])
        self.assertNotIn('B', self.ml.active)

    def test_toggle_refuses_an_indexed_disabled_provider(self):
        self.add('Child.esp', masters=('Master.esm',))
        self.organizer.getFileOrigins = lambda name: ['A', 'B']
        with patch.object(self.ml, 'setActive') as setter, self.assertRaisesRegex(ValueError, 'indexed providers'):
            self.toggle()
        setter.assert_not_called()
        self.assertFalse(self.backups.exists())

    def race(self, at, filename):
        from mo2_codex_bridge import mod_toggle
        self.add()
        original = mod_toggle._read_target
        calls = 0
        path = self.folder / filename

        def read(*args, **kwargs):
            nonlocal calls
            calls += 1
            result = original(*args, **kwargs)
            if calls == at:
                path.write_bytes(b'Child.esp\n')
            return result
        with patch.object(mod_toggle, '_read_target', side_effect=read), \
             patch.object(self.ml, 'setActive', wraps=self.ml.setActive) as setter, \
             self.assertRaises((ValueError,RuntimeError)) as caught:
            self.toggle()
        self.assertEqual(setter.call_count, int(at == 3))
        self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], at == 3)
        self.assertEqual(path.read_bytes(), b'Child.esp\n')

    def test_saved_edit_during_prewrite_header_read(self):
        self.race(2, 'plugins.txt')

    def test_saved_edit_during_final_header_read(self):
        self.race(3, 'plugins.txt')

    def test_modlist_edit_during_final_header_read(self):
        self.race(3, 'modlist.txt')

    def test_loadorder_edit_during_final_header_read(self):
        self.race(3, 'loadorder.txt')

    def test_preview_identifies_retained_dependents_and_changed_requirement(self):
        self.add('Child.esp', masters=())
        self.registry['A']['Dependent.esp'] = dict(masters=['Child.esp'], master=False, light=False)
        self.save()
        plan = self.preview()
        self.assertEqual(plan['active_dependents'], ['Dependent.esp'])
        self.assertEqual(plan['released_masters'], ['Master.esm'])

    def test_no_interference_with_other_profile_or_stale_token_from_another_session(self):
        plan = self.preview()
        with patch.object(self.ops.mod_previews, 'key', b'different'), self.assertRaisesRegex(ValueError, 'stale'):
            self.toggle(plan_token=plan['plan_token'])
        self.assertFalse(self.backups.exists())

    def test_multiple_new_plugins_report_possible_native_dialog(self):
        for i in range(25):
            self.add('Item-%03d.esp' % i)
        plan = self.preview()
        self.assertEqual(plan['omitted'], 1)
        self.assertTrue(plan['native_multiple_plugin_notice_possible'])
        self.assertEqual(plan['required_masters'], ['Child.esp'])
        self.assertEqual(len(plan['added_plugins']), 24)

    def test_request_validation_and_busy_preview(self):
        for args in ({'extra':0}, {'mod':1}, {'active':'true'}):
            with self.subTest(args=args), self.assertRaises(ValueError):
                self.preview(**args)
        self.ops.running.add('Fixture')
        self.assertIsNone(self.preview()['plan_token'])


class ExactInventory(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown

    def exact(self, name='Child.esp', **params):
        return self.ops.dispatch('inventory', dict(kind='plugins',exact=name,**params))

    def test_only_one_native_row_and_no_revision(self):
        row = self.ops.snapshot()['plugins'][1]
        with patch.object(self.ops,'snapshot',side_effect=AssertionError), \
             patch.object(self.organizer.pl,'state',wraps=self.organizer.pl.state) as state:
            answer = self.exact()
            self.assertNotIn('revision', answer)
            self.assertEqual(answer['items'], [row])
            state.assert_called_once_with('Child.esp')
            self.assertEqual(self.exact('Missing.esp')['matched'], 0)
            self.assertEqual(state.call_count, 1)
        compact = self.exact(compact=True)['items'][0]
        self.assertEqual(compact['master_count'], 1)
        self.assertNotIn('masters', compact)
        self.assertEqual(compact['origin'], row['origin'])

    def test_preserve_unknown_activation(self):
        self.organizer.pl.state = lambda name: None
        result = self.exact(compact=True)
        self.assertTrue(result['items'][0]['activation_unknown'])
        self.assertEqual(result['unknown_activation_count'],1)
        self.assertTrue(result['incomplete'])

    def test_reject_stale_names_profile_and_order_index(self):
        pl = self.organizer.pl
        with patch.object(pl, 'pluginNames', side_effect=[pl.order, []]), self.assertRaises(ValueError):
            self.exact()
        with patch.object(self.organizer, 'profileName', side_effect=['Test','Elsewhere']), self.assertRaises(ValueError):
            self.exact()
        self.ops._priority_index_unverified = True
        with self.assertRaisesRegex(RuntimeError,'index'):
            self.exact()

    def test_bad_arguments_case_and_ambiguous_names(self):
        for name in ('CHILD.esp',None,'','../Child.esp', 'Child.txt', 'x'*1024+'.esp'):
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.exact(name)
        with self.assertRaises(ValueError):
            self.exact(query='ignored')
        self.organizer.pl.order.append('CHILD.ESP')
        with self.assertRaisesRegex(ValueError,'Ambiguous'):
            self.exact()

