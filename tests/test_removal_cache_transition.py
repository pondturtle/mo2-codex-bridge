"""Model invalid native mod indexes between removeMod and organizer refresh."""
from pathlib import Path
from unittest import mock

import test_operation_fixes as base
from mo2_codex_bridge.mod_persistence import ModListPersistence


class RemovalCacheTransitionTests(base.OperationFixture):
    def setUp(self):
        super().setUp()
        self.folder,self.original_lists=self.make_disposable()
        self.cache_invalid=False
        self.invalid_snapshot_attempts=0
        self.refresh_calls=0
        self.after_remove=None
        self.after_refresh=None
        self.fail_refresh=False
        self.keep_invalid_after_refresh=False
        snapshot=self.ops.snapshot
        def native_snapshot(**options):
            if self.cache_invalid:
                self.invalid_snapshot_attempts+=1
                raise RuntimeError('controlled invalid mod index 284 before native refresh')
            return snapshot(**options)
        self.ops.snapshot=native_snapshot
        remove=self.organizer.ml.removeMod
        def native_remove(mod):
            result=remove(mod)
            self.cache_invalid=True
            if self.after_remove: self.after_remove()
            return result
        self.organizer.ml.removeMod=native_remove
        refresh=self.ops.refresh
        def native_refresh():
            self.refresh_calls+=1
            if self.fail_refresh: raise OSError('controlled native refresh failure')
            refresh()
            if not self.keep_invalid_after_refresh: self.cache_invalid=False
            if self.after_refresh: self.after_refresh()
        self.ops.refresh=native_refresh

    def remove(self):
        return self.change('remove_mod',mod='Disposable',acknowledge_shared_folder=True)

    def test_native_invalid_cache_is_refreshed_before_first_full_snapshot(self):
        result=self.remove()
        self.assertTrue(result['removed'])
        self.assertEqual(self.refresh_calls,1)
        self.assertEqual(self.invalid_snapshot_attempts,0)
        self.assertFalse(self.folder.exists())
        self.assertIs(result['payload_backup_created'], False)
        for name,content in self.original_lists.items():
            self.assertEqual((self.root/'profile'/name).read_bytes(),content)

    def test_refresh_failure_preserves_profile_metadata_and_original_error(self):
        self.fail_refresh=True
        with self.assertRaisesRegex(OSError,'controlled native refresh failure') as caught: self.remove()
        failure=caught.exception.bridge_failure
        self.assertEqual(failure['recovery_details']['stage'],'refresh-after-native-remove')
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertIs(failure['recovery_details']['restoring_mod_files_requires_user_backup'], True)
        # A failed rebuild cannot safely probe the invalid native indexes.
        self.assertEqual(self.invalid_snapshot_attempts, 0)
        self.assertNotIn('observed_state', failure)
        self.assertTrue(failure['model_refresh_required'])
        self.assertIn('controlled native refresh failure', failure['message'])
        backup=self.ops.data/'backups'/failure['backup_id']
        self.assertIn(b'+Disposable', (backup/'saved-profile/modlist.txt').read_bytes())
        self.assertFalse((backup/'removed-mod').exists())
        self.assertFalse(self.folder.exists())
        self.assertFalse(failure['recovery_details']['automatic_rollback_attempted'])

    def test_profile_identity_change_after_remove_blocks_refresh_without_enumeration(self):
        self.after_remove=lambda:setattr(self.organizer,'profileName',lambda:'Synthetic other profile')
        with self.assertRaisesRegex(RuntimeError,'Profile or instance changed') as caught: self.remove()
        self.assertEqual(self.refresh_calls,0)
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertIs(caught.exception.bridge_failure['recovery_details']['payload_backup_created'], False)

    def test_root_identity_change_after_remove_blocks_refresh_without_enumeration(self):
        self.after_remove=lambda:setattr(self.organizer,'modsPath',lambda:str(self.root/'SyntheticOtherMods'))
        with self.assertRaisesRegex(RuntimeError,'Profile or instance changed'): self.remove()
        self.assertEqual(self.refresh_calls,0)
        self.assertFalse((self.root/'SyntheticOtherMods').exists())

    def test_game_start_after_native_remove_blocks_refresh(self):
        self.after_remove=lambda:self.ops.running.add('controlled fake game')
        with self.assertRaisesRegex(RuntimeError,'tool is running'): self.remove()
        self.assertEqual(self.refresh_calls,0)
        self.assertFalse(self.folder.exists())

    def test_profile_change_during_refresh_blocks_plugin_save(self):
        self.after_refresh=lambda:setattr(self.organizer,'profileName',lambda:'Synthetic other profile')
        with mock.patch.object(self.organizer.pl,'setPriority',wraps=self.organizer.pl.setPriority) as setter:
            with self.assertRaisesRegex(RuntimeError,'Profile or instance changed'): self.remove()
            setter.assert_not_called()
        self.assertEqual(self.refresh_calls,1)

    def test_survivor_state_edit_during_refresh_is_detected_not_overwritten(self):
        self.after_refresh=lambda:self.organizer.pl.active.discard('Child.esp')
        with mock.patch.object(self.organizer.pl,'setPriority',wraps=self.organizer.pl.setPriority) as setter:
            with self.assertRaisesRegex(RuntimeError,'Surviving plugin identity'): self.remove()
            setter.assert_not_called()
        self.assertNotIn('Child.esp',self.organizer.pl.active)

    def test_unhealed_native_cache_is_not_reported_as_success(self):
        self.keep_invalid_after_refresh=True
        with mock.patch.object(self.organizer.pl,'setPriority',wraps=self.organizer.pl.setPriority) as setter:
            with self.assertRaisesRegex(RuntimeError,'controlled invalid mod index') as caught: self.remove()
            setter.assert_not_called()
        self.assertTrue(caught.exception.bridge_failure['changes_may_have_occurred'])
        self.assertIs(caught.exception.bridge_failure['recovery_details']['payload_backup_created'], False)


class RemovalUnchangedPluginTests(base.OperationFixture):
    def setUp(self):
        super().setUp()
        mod = self.organizer.createMod('Disposable')
        self.organizer.ml.setActive('Disposable', True)
        self.folder = Path(mod.absolutePath())
        (self.folder / 'fixture.ini').write_bytes(b'disposable fixture')

    def remove(self):
        return self.change('remove_mod', mod='Disposable', acknowledge_shared_folder=True)

    def test_exact_native_plugin_lists_reused_without_another_save_signal(self):
        paths = [self.root / 'profile' / name for name in ('plugins.txt', 'loadorder.txt')]
        before = [path.read_bytes() for path in paths]
        with mock.patch.object(self.organizer.pl, 'setPriority', wraps=self.organizer.pl.setPriority) as setter:
            result = self.remove()
        setter.assert_not_called()
        self.assertTrue(result['reused_saved_plugin_lists'])
        self.assertTrue(result['persisted'] and result['modlist_persisted'])
        self.assertEqual([path.read_bytes() for path in paths], before)
        self.assertIs(result['payload_backup_created'], False)
        self.assertFalse(self.folder.exists())

    def test_missing_inactive_row_blocks_removal_before_any_change(self):
        plugins = self.root / 'profile' / 'plugins.txt'
        self.organizer.pl.active.remove('Child.esp')
        self.organizer.pl.refresh_indexes()
        plugins.write_text('# MO2\n', encoding='utf-8')
        with mock.patch.object(self.organizer.pl, 'setPriority', wraps=self.organizer.pl.setPriority) as setter:
            with self.assertRaisesRegex((ValueError, RuntimeError), 'inactive plugin'):
                self.remove()
        setter.assert_not_called()
        self.assertTrue(self.folder.exists())
        self.assertEqual(plugins.read_text(encoding='utf-8'), '# MO2\n')

    def test_non_ascii_saved_bytes_do_not_use_the_no_write_path(self):
        plugins = self.root / 'profile' / 'plugins.txt'
        plugins.write_bytes(b'# Comment encoding is uncertain \xe9\n*Child.esp\n')
        with mock.patch.object(self.organizer.pl, 'setPriority', wraps=self.organizer.pl.setPriority) as setter:
            result = self.remove()
        setter.assert_called_once()
        self.assertNotIn('reused_saved_plugin_lists', result)

    def test_stale_derived_indexes_still_use_native_save_signal(self):
        refresh = self.ops.refresh

        def forget_indexes():
            refresh()
            self.organizer.pl.derived['Child.esp'] = 99

        self.ops.refresh = forget_indexes
        with mock.patch.object(self.organizer.pl, 'setPriority', wraps=self.organizer.pl.setPriority) as setter:
            result = self.remove()
        setter.assert_called_once()
        self.assertNotIn('reused_saved_plugin_lists', result)
        self.assertEqual(self.organizer.pl.derived['Child.esp'], 1)

    def test_late_saved_plugin_edit_reports_partial_removal_and_retains_backup(self):
        verify = ModListPersistence.verify
        original = (self.root / 'profile/plugins.txt').read_bytes()

        def verify_then_edit(owner, mods, check_live):
            result = verify(owner, mods, check_live)
            path = self.root / 'profile' / 'plugins.txt'
            path.write_bytes(path.read_bytes().replace(b'*Child.esp', b'Child.esp'))
            return result

        with (mock.patch.object(ModListPersistence, 'verify', verify_then_edit),
              self.assertRaisesRegex(RuntimeError, 'Saved plugin state changed while verifying removal') as caught):
            self.remove()
        failure = caught.exception.bridge_failure['recovery_details']
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertIs(failure['payload_backup_created'], False)
        self.assertFalse(self.folder.exists())
        backup = self.ops.data / 'backups' / failure['backup_id']
        self.assertEqual((backup / 'saved-profile/plugins.txt').read_bytes(), original)
