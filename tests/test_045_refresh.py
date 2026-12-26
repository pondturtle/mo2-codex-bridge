"""GUI-thread refresh sequencing with independent fixture lists and provider views."""
import shutil
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_priority_index_refresh as priority
from mo2_codex_bridge import profile_usage


class RefreshHooks(unittest.TestCase):
    def owner(self):
        return priority.NativeRefreshWaitTests().owner(repeat=False)

    def test_busy_at_submission_cannot_consume_new_refresh(self):
        owner = self.owner()
        with self.assertRaisesRegex(RuntimeError, 'another refresh'):
            owner.refresh_sync()
        self.assertEqual(owner.organizer.history, [])

    def test_second_refresh_started_from_completion_is_not_success(self):
        owner = self.owner()
        owner.wait_for_native_idle()
        finish = owner.organizer.finish

        def overlap():
            finish()
            owner.organizer.refreshing = 'overlap'

        owner.organizer.finish = overlap
        with self.assertRaisesRegex(RuntimeError, 'another refresh'):
            owner.refresh_sync()
        self.assertEqual(owner.organizer.history[-1], ('finished', 'requested'))

    def test_disconnected_callback_is_not_an_idle_signal(self):
        owner = self.owner()
        owner.organizer.onNextRefresh = lambda *_: False
        with self.assertRaisesRegex(RuntimeError, 'callback is unavailable'):
            owner.wait_for_native_idle()

    def test_timeout_does_not_issue_a_new_refresh(self):
        owner = self.owner()
        owner.organizer.finish = lambda: None
        with self.assertRaisesRegex(RuntimeError, 'timed out'):
            owner.wait_for_native_idle()
        self.assertEqual(owner.organizer.history, [])
        self.assertEqual(len(owner.organizer.callbacks), 1)


class RefreshFixture(unittest.TestCase):
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.addCleanup(self.temporary.cleanup)
        self.addCleanup(self.ops.conflict_scans.close)
        self.owner = priority.NativeRefreshWaitTests().owner(repeat=False)
        self.events = self.owner.organizer.history
        self.ops.wait_for_native_idle = self.owner.wait_for_native_idle
        self.ops.refresh = Mock(side_effect=self.owner.refresh_sync)

    def refuse_after_write(self, action, **params):
        with self.assertRaises((ValueError, RuntimeError)) as caught:
            self.change(action, **params)
        failure = caught.exception.bridge_failure
        self.assertIs(failure['changes_may_have_occurred'], True)
        backup = self.root / 'data/backups' / failure['backup_id']
        self.assertTrue((backup / 'error.json').is_file())
        self.assertFalse((backup / 'result.json').exists())
        self.assertTrue(self.ops._priority_index_unverified)
        with self.assertRaisesRegex(RuntimeError, 'unverified'):
            self.ops.dispatch('file_conflict', {'path': 'sample.txt'})


class VisibilityTests(RefreshFixture):
    def setUp(self):
        super().setUp()
        self.visible = self.root / 'mods/A/sample.txt'
        self.hidden = self.visible.with_suffix('.txt.mohidden')
        self.visible.write_bytes(b'original')
        self.b = self.root / 'mods/B/sample.txt'
        self.rebuild()

        def refresh():
            self.owner.refresh_sync()
            self.rebuild()

        self.ops.refresh.side_effect = refresh
        self.organizer.getFileOrigins = lambda path: list(self.index)
        self.organizer.resolvePath = lambda path: (
            str(self.root / 'mods' / self.index[0] / path) if self.index else '')

    def rebuild(self):
        ml = self.organizer.ml
        self.index = [name for name in reversed(ml.order) if name in ml.active
                      and (self.root / 'mods' / name / self.visible.name).is_file()]

    def flip(self, hide=True):
        return self.change('hide_file' if hide else 'unhide_file', mod='A', path='sample.txt')

    def test_both_directions_wait_for_real_rebuild_and_verify_absence(self):
        self.flip()
        self.assertEqual(self.events, [('finished', 'older'), ('requested', True, None), ('finished', 'requested')])
        self.assertEqual(self.index, [])
        self.owner.organizer.refreshing = 'older'
        self.flip(False)
        self.assertEqual(self.events[:3], self.events[3:])
        self.assertEqual(self.index, ['A'])
        self.assertEqual(self.visible.read_bytes(), b'original')

    def test_higher_priority_provider_keeps_winning(self):
        self.b.write_bytes(b'other')
        self.rebuild()
        self.flip()
        self.assertEqual(self.index, ['B'])
        self.flip(False)
        self.assertEqual(self.index, ['B', 'A'])

    def test_winner_changes_in_both_directions(self):
        self.b.write_bytes(b'other')
        self.organizer.ml.order.reverse()
        self.organizer.ml.write_files()
        self.rebuild()
        self.flip()
        self.assertEqual(self.index, ['B'])
        self.flip(False)
        self.assertEqual(self.index, ['A', 'B'])

    def test_inactive_provider_never_appears(self):
        self.organizer.ml.setActive('A', False)
        self.rebuild()
        self.flip()
        self.flip(False)
        self.assertEqual(self.index, [])

    def test_idle_wait_source_replacement_blocks_rename(self):
        replacement = self.visible.with_suffix('.new')
        replacement.write_bytes(b'original')
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and replacement.replace(self.visible)
        with self.assertRaisesRegex(RuntimeError, 'changed before rename'):
            self.flip()
        self.assertTrue(self.visible.exists())
        self.assertFalse(self.hidden.exists())
        self.ops.refresh.assert_not_called()

    def test_idle_wait_new_destination_blocks_unhide(self):
        self.visible.rename(self.hidden)
        self.rebuild()
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and self.visible.write_bytes(b'other')
        with self.assertRaisesRegex(ValueError, 'visible file already exists'):
            self.flip(False)
        self.assertEqual(self.visible.read_bytes(), b'other')
        self.assertEqual(self.hidden.read_bytes(), b'original')
        self.ops.refresh.assert_not_called()

    def test_permission_revoked_during_wait(self):
        def revoke(*, wait=True):
            if not wait:
                return
            self.ops.write_policy_guard = Mock(side_effect=RuntimeError('revoked'))

        self.ops.wait_for_native_idle = revoke
        with self.assertRaisesRegex(RuntimeError, 'revoked'):
            self.flip()
        self.assertTrue(self.visible.exists())
        self.ops.refresh.assert_not_called()

    def test_wait_changed_saved_files_blocks_before_rename(self):
        path = self.root / 'profile/plugins.txt'
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and path.write_bytes(b'changed')
        with self.assertRaisesRegex(RuntimeError, 'Saved profile changed') as caught:
            self.flip()
        self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], False)
        self.assertTrue(self.visible.exists())
        self.ops.refresh.assert_not_called()

    def test_wait_changed_active_profile_blocks_before_rename(self):
        self.ops.wait_for_native_idle = lambda *, wait=True: wait and setattr(self.organizer, 'profileName', lambda: 'Wrong')
        with self.assertRaisesRegex(RuntimeError, 'Profile changed'):
            self.flip()
        self.assertTrue(self.visible.exists())
        self.ops.refresh.assert_not_called()

    def test_stale_visible_provider_after_hide_is_partial(self):
        self.ops.refresh.side_effect = self.owner.refresh_sync
        self.refuse_after_write('hide_file', mod='A', path='sample.txt')
        self.assertTrue(self.hidden.exists())

    def test_lower_priority_stale_winner_even_if_origin_was_added(self):
        self.b.write_bytes(b'other')
        self.visible.rename(self.hidden)
        self.organizer.ml.order.reverse()
        self.organizer.ml.write_files()
        self.rebuild()
        self.ops.refresh.side_effect = lambda: self.index.append('A')
        self.refuse_after_write('unhide_file', mod='A', path='sample.txt')

    def test_missing_original_origin_blocks_before_rename(self):
        self.index.clear()
        with self.assertRaisesRegex(RuntimeError, 'origins') as caught:
            self.flip()
        self.assertIs(caught.exception.bridge_failure['changes_may_have_occurred'], False)
        self.assertTrue(self.visible.exists())
        self.ops.refresh.assert_not_called()

    def test_active_saved_name_hidden_by_startup_repair_is_checked_for_both_actions(self):
        (self.root / 'profile/plugins.txt').write_bytes(b'*Caf\xe9.esp\r\n')
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            for action in ('hide_file', 'unhide_file'):
                with self.subTest(action=action), self.assertRaises(ValueError) as caught:
                    self.change(action, mod='A', path='sample.txt', _source='untrusted')
                self.assertEqual(caught.exception.bridge_failure['phase'], 'preflight')
        self.assertFalse((self.root / 'data/backups').exists())
        self.ops.refresh.assert_not_called()

    def test_missing_provider_after_unhide_is_partial(self):
        self.visible.rename(self.hidden)
        self.rebuild()
        self.ops.refresh.side_effect = self.owner.refresh_sync
        self.refuse_after_write('unhide_file', mod='A', path='sample.txt')
        self.assertTrue(self.visible.exists())

    def test_other_provider_lost_during_refresh(self):
        self.b.write_bytes(b'other')
        self.rebuild()
        self.ops.refresh.side_effect = self.index.clear
        self.refuse_after_write('hide_file', mod='A', path='sample.txt')

    def test_same_bytes_different_file_after_refresh(self):
        replacement = self.visible.with_suffix('.new')
        replacement.write_bytes(b'original')

        def replace():
            replacement.replace(self.hidden)
            self.rebuild()

        self.ops.refresh.side_effect = replace
        self.refuse_after_write('hide_file', mod='A', path='sample.txt')


class ProfileTests(RefreshFixture):
    def setUp(self):
        super().setUp()
        self.target = self.root / 'Other'
        shutil.copytree(self.root / 'profile', self.target)
        (self.target / 'modlist.txt').write_bytes(b'# MO2\n-B\n+A\n')
        (self.target / 'plugins.txt').write_bytes(b'# MO2\nChild.esp\n')
        self.selector = self.ops.profile_selector = Mock(side_effect=self.select)

    def select(self, profile):
        self.events.append(('select', profile))
        self.organizer.profileName = lambda: profile
        self.organizer.profilePath = lambda: str(self.target)
        self.owner.organizer.refreshing = 'profile'
        self.owner.organizer.callbacks.append(self.populate)

    def populate(self):
        self.organizer.ml.active = {'A'}
        self.organizer.pl.active = {'Master.esm'}
        self.organizer.pl.refresh_indexes()

    def test_selector_native_rebuild_is_awaited_without_duplicate_refresh(self):
        result = self.change('select_profile', profile='Other')
        self.assertEqual(result['profile'], 'Other')
        self.assertEqual(self.events, [('finished', 'older'), ('select', 'Other'), ('finished', 'profile')])
        self.ops.refresh.assert_not_called()

    def test_name_only_does_not_prove_the_target_path(self):
        self.selector.side_effect = lambda name: setattr(self.organizer, 'profileName', lambda: name)
        self.refuse_after_write('select_profile', profile='Other')

    def test_stale_mod_and_plugin_views_are_not_success(self):
        self.populate = lambda: None
        self.refuse_after_write('select_profile', profile='Other')

    def test_stale_plugin_view_alone_is_not_success(self):
        self.populate = lambda: setattr(self.organizer.ml, 'active', {'A'})
        self.refuse_after_write('select_profile', profile='Other')

    def test_activation_only_target_still_requires_matching_activation(self):
        (self.target / 'loadorder.txt').unlink()
        self.populate = lambda: setattr(self.organizer.ml, 'active', {'A'})
        self.refuse_after_write('select_profile', profile='Other')

    def test_order_only_target_still_requires_matching_order(self):
        (self.target / 'plugins.txt').unlink()
        (self.target / 'loadorder.txt').write_bytes(b'Master.esm\nOther.esp\n')
        self.refuse_after_write('select_profile', profile='Other')

    def test_activation_only_target_with_matching_view(self):
        (self.target / 'loadorder.txt').unlink()
        self.assertEqual(self.change('select_profile', profile='Other')['profile'], 'Other')

    def test_order_only_target_with_matching_view(self):
        (self.target / 'plugins.txt').unlink()
        self.assertEqual(self.change('select_profile', profile='Other')['profile'], 'Other')

    def test_old_profile_written_over_target_is_not_its_own_oracle(self):
        def stale():
            for leaf in ('plugins.txt', 'modlist.txt'):
                shutil.copyfile(self.root / 'profile' / leaf, self.target / leaf)

        self.populate = stale
        self.refuse_after_write('select_profile', profile='Other')

    def test_wait_changes_target_before_switch(self):
        self.ops.wait_for_native_idle = lambda: (self.target / 'modlist.txt').write_bytes(b'+B\n+A\n')
        with self.assertRaisesRegex(RuntimeError, 'Target profile changed'):
            self.change('select_profile', profile='Other')
        self.selector.assert_not_called()

    def test_wait_changes_source_before_switch(self):
        self.ops.wait_for_native_idle = lambda: self.organizer.ml.active.clear()
        with self.assertRaisesRegex(RuntimeError, 'state changed'):
            self.change('select_profile', profile='Other')
        self.selector.assert_not_called()

    def test_target_unsafe_saved_name_refused_before_backup(self):
        (self.target / 'plugins.txt').write_bytes(b'*Caf\xe9.esp\r\n')
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            with self.assertRaises(ValueError) as caught:
                self.change('select_profile', profile='Other')
        self.assertEqual(caught.exception.bridge_failure['phase'], 'preflight')
        self.assertFalse((self.root / 'data/backups').exists())
        self.selector.assert_not_called()

    def test_utf8_only_target_order_name_unwritable_even_when_unlisted(self):
        (self.target / 'loadorder.txt').write_bytes('Master.esm\n\u5c71.esp\n'.encode())
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            with self.assertRaisesRegex(ValueError, 'save this plugin name') as caught:
                self.change('select_profile', profile='Other', _target='untrusted')
        self.assertEqual(caught.exception.bridge_failure['phase'], 'preflight')
        self.assertFalse((self.root / 'data/backups').exists())
        self.selector.assert_not_called()

    def test_non_skyrim_game_does_not_inherit_skyrim_plugin_list_format(self):
        game = self.organizer.managedGame()
        game.gameShortName = lambda: 'OtherGame'
        self.organizer.managedGame = lambda: game
        (self.target / 'plugins.txt').write_bytes(b'*Caf\xe9.esp\r\n')
        (self.target / 'loadorder.txt').write_bytes(b'\xff\xff')
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            with self.assertRaisesRegex(ValueError, 'Skyrim SE only'):
                self.change('select_profile', profile='Other')
        self.selector.assert_not_called()
        self.assertFalse((self.root / 'data/backups').exists())

    def test_lost_target_lists_during_switch_are_not_fresh_evidence(self):
        populate = self.populate

        def drop():
            populate()
            (self.target / 'plugins.txt').unlink()

        self.populate = drop
        self.refuse_after_write('select_profile', profile='Other')
