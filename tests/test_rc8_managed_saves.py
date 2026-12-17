"""Independent saved-list edits during native installer and removal transitions."""
from types import SimpleNamespace
from unittest.mock import patch

from mo2_codex_bridge.job_store import JobStore
from mo2_codex_bridge.persistence import PluginPersistence
import test_operation_fixes as fixtures
import test_staged_update_resume as staged


def replace(path, old, new):
    data = path.read_bytes()
    if data.count(old) != 1:
        raise AssertionError('Expected exactly one fixture row')
    temp = path.with_suffix('.fresh')
    temp.write_bytes(data.replace(old, new))
    temp.replace(path)
    return path.read_bytes()


class ManagedSaves(fixtures.OperationFixture):
    restart_receipts = staged.StagedResumeTests.restart_receipts
    preview = staged.StagedResumeTests.preview

    def setUp(self):
        super().setUp()
        self.organizer.appVersion = lambda: SimpleNamespace(displayString=lambda: '2.5.2')
        self.enterContext(patch('mo2_codex_bridge.plugin_order_locks.live_locked_names', return_value=()))
        self.pl = self.organizer.pl
        self.plugins = self.root / 'profile/plugins.txt'
        self.order = self.root / 'profile/loadorder.txt'
        self.registry['A']['Survivor.esp'] = dict(self.registry['A']['Child.esp'])
        self.refresh()
        self.pl.write_files()

    def disputed(self, action, when=lambda: True, *, active=True):
        if not active:
            self.pl.active.remove('Survivor.esp')
            self.pl.refresh_indexes()
            self.pl.write_files()
        original = self.plugins.read_bytes()
        self.pl.commit_calls.clear()
        evidence = []

        def refresh():
            self.refresh()
            if not evidence and when():
                before, after = b'*Survivor.esp', b'Survivor.esp'
                if not active:
                    before, after = after, before
                evidence.append((replace(self.plugins, before, after), len(self.pl.commit_calls)))

        self.ops.refresh = refresh
        with self.assertRaisesRegex(RuntimeError, 'Saved plugin choices changed') as error:
            action()
        failure = error.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue(failure['error_recorded'])
        folder = getattr(self, 'original_backup', self.ops.data / 'backups' / failure['backup_id'])
        self.assertEqual((folder / 'saved-profile/plugins.txt').read_bytes(), original)
        self.assertEqual(evidence, [(self.plugins.read_bytes(), len(self.pl.commit_calls))])
        self.assertEqual('Survivor.esp' in self.pl.active, active)

    def test_inactive_survivor_enabled_on_disk_before_install_save(self):
        self.disputed(lambda: self.install_change(active=False), active=False)
        self.assertEqual(self.pl.commit_calls, [])

    def update(self):
        return self.change('update_archive', mod='B', archive=str(self.archive),
                           name='Replacement', activate_update=True)

    def test_disputed_intermediate_update_preserves_previous_provider(self):
        self.disputed(self.update, lambda: self.ops.is_active('Replacement'))
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(len(self.pl.commit_calls), 0)  # Disabled staging reused the exact native pair.

    def test_disputed_final_update_leaves_partial_receipt(self):
        self.disputed(self.update, lambda: not self.ops.is_active('B'))
        self.assertEqual(len(self.pl.commit_calls), 1)  # Disabled staging reused the exact native pair.

    def test_resumed_update_does_not_replace_later_saved_choice(self):
        self.store = JobStore(self.ops.data)
        self.ops.recovery_job = self.store.get
        preview = staged.StagedResumeTests.interrupted_stage(self)
        self.disputed(lambda: staged.StagedResumeTests.request(self, preview))
        self.assertEqual(len(self.install_calls), 1)
        self.restart_receipts()
        self.assertEqual(self.store['resume-first']['status'], 'failed')
        self.assertTrue(self.store['resume-first']['failure']['changes_may_have_occurred'])

    def remove(self):
        return self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)

    def test_data_only_removal_reuse_miss_does_not_authorize_overwrite(self):
        self.organizer.createMod('Disposable')
        self.organizer.ml.setActive('Disposable', True)
        self.disputed(self.remove)
        self.assertEqual(self.pl.commit_calls, [])

    def test_removal_of_owned_plugin_still_checks_survivors(self):
        self.make_disposable()
        self.disputed(self.remove, active=False)
        self.assertEqual(self.pl.commit_calls, [])

    def test_conflicting_order_in_both_lists_at_last_callback_is_preserved(self):
        # Exercise the actual save callback, not the exact-ASCII reuse path.
        self.plugins.write_bytes(b'# \xe9\r\n' + self.plugins.read_bytes())
        commit = PluginPersistence.commit
        def intercept(owner, order, active, **kwargs):
            callback = kwargs['before_write']
            def contested():
                for path in (self.order, self.plugins):
                    rows = path.read_bytes().splitlines(keepends=True)
                    rows[-2:] = reversed(rows[-2:])
                    path.write_bytes(b''.join(rows))
                callback()
            return commit(owner, order, active, **dict(kwargs, before_write=contested))

        with (patch.object(PluginPersistence, 'commit', intercept),
              self.assertRaisesRegex(RuntimeError, 'Saved plugin choices changed')):
            self.install_change(active=False)
        self.assertEqual(self.pl.commit_calls, [])
        self.assertEqual(self.order.read_bytes().splitlines()[-1], b'Child.esp')
        self.assertEqual(self.plugins.read_bytes().splitlines()[-1], b'*Child.esp')


    def test_removed_plugin_saved_inactive_is_an_expected_native_transition(self):
        self.make_disposable()
        def refresh():
            self.refresh()
            replace(self.plugins, b'*Owned.esp', b'Owned.esp')
        self.ops.refresh = refresh
        result = self.remove()
        self.assertTrue(result['persisted'])
        self.assertNotIn(b'Owned.esp', self.plugins.read_bytes())

    def test_preexisting_unavailable_rows_are_retained_in_original_evidence(self):
        for path in (self.order, self.plugins):
            path.write_bytes(path.read_bytes() + b'Unavailable.esp\n')
        before = self.plugins.read_bytes()
        result = self.install_change(active=False)
        self.assertTrue(result['persisted'])
        folder = self.ops.data / 'backups' / result['backup_id']
        self.assertEqual((folder / 'saved-profile/plugins.txt').read_bytes(), before)

    def test_new_inactive_row_is_not_assumed_to_be_an_old_unavailable_row(self):
        self.new_specs = {'ZAddition.esp': dict(self.registry['A']['Child.esp'])}
        self.write_fixture_archive()
        def refresh():
            self.refresh()
            if 'ZAddition.esp' in self.pl.order:
                self.pl.write_files()
                replace(self.plugins, b'*ZAddition.esp', b'ZAddition.esp')
        self.ops.refresh = refresh
        with self.assertRaisesRegex(RuntimeError, 'Saved plugin choices changed'):
            self.install_change(active=True)
        self.assertEqual(self.pl.commit_calls, [])
        self.assertIn(b'ZAddition.esp', self.plugins.read_bytes().splitlines())

    def test_clean_delayed_generation_with_new_plugin(self):
        self.new_specs = {'ZAddition.esp': dict(self.registry['A']['Child.esp'])}
        self.write_fixture_archive()
        self.pl.defer_save = True
        pending = []
        def wait(predicate, timeout):
            if not predicate() and self.pl.commit_calls:
                pending.append(True)
                self.pl.write_files()
            return predicate()
        self.ops.wait_until = wait
        result = self.install_change(active=True)
        self.assertTrue(result['persisted'] and pending)
        self.assertIn(b'*ZAddition.esp', self.plugins.read_bytes().splitlines())


class FreshInstallReceipts(fixtures.OperationFixture):
    def after_save(self, old, new, *, active=False):
        modlist = self.root / 'profile/modlist.txt'
        # Force the real save path even for a disabled stage. The fast path
        # only accepts exact ASCII lists and emits no save callback.
        path = self.root / 'profile/plugins.txt'
        path.write_bytes(b'# \xe9\r\n' + path.read_bytes())
        save = self.organizer.pl.write_files
        observed = []
        def save_then_edit():
            save()
            observed.append(replace(modlist, old, new))
        store = JobStore(self.ops.data)
        before = self.ops.snapshot()
        params = dict(expected_profile=before['profile'], expected_revision=before['revision'],
                      active=active, name='New version', archive=str(self.archive))
        job = dict(job_id='fresh-save', action='install_archive', status='running', params=params)
        store.reserve(job, mutation=True)
        self.ops.link_job_backup = lambda folder: store.link_backup(job, folder)
        with patch.object(self.organizer.pl, 'write_files', save_then_edit):
            try:
                result = self.ops.dispatch(job['action'], params)
            except RuntimeError as error:
                job.update(status='failed', failure=error.bridge_failure)
            else:
                job.update(status='done', result=result)
        store.complete(job)
        self.assertEqual(observed, [modlist.read_bytes()])
        self.assertEqual(len(self.install_calls), 1)
        return JobStore(self.ops.data)[job['job_id']]

    def test_disabled_install_toggle_after_plugin_save_invalidates_receipt(self):
        job = self.after_save(b'-New version', b'+New version')
        self.assertEqual(job['status'], 'failed')
        self.assertTrue(job['failure']['changes_may_have_occurred'])
        folder = self.ops.data / 'backups' / job['failure']['backup_id']
        self.assertTrue((folder / 'error.json').is_file())
        self.assertFalse((folder / 'result.json').exists())
        self.assertIn('Saved mod order changed', job['failure']['message'])
        self.assertNotIn('result', job)

    def test_active_install_with_unrelated_mod_drift_invalidates_receipt(self):
        job = self.after_save(b'+B', b'-B', active=True)
        self.assertEqual(job['status'], 'failed')
        self.assertTrue(job['failure']['changes_may_have_occurred'])

    def test_harmless_modlist_comment_still_verifies(self):
        job = self.after_save(b'# MO2', b'# Another native writer')
        self.assertEqual(job['status'], 'done')
        self.assertTrue(job['result']['persisted'])
        self.assertIn('modlist.txt', job['result']['verified_files'])
