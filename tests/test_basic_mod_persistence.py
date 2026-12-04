"""Exercise native left-pane changes and saved state in a disposable profile."""
import json
import unittest
from unittest.mock import Mock, patch

import test_bridge


class BasicModPersistenceTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def test_enable_disable_and_move_wait_for_native_saved_state(self):
        ml = self.organizer.ml
        disk = self.root / 'profile/modlist.txt'
        other = self.root / 'other-profile'
        other.mkdir()
        other_saved = other / 'modlist.txt'
        original_other = b'# Another profile\n-A\n+B\n'
        other_saved.write_bytes(original_other)
        ml.defer_save = True
        waits = []

        def delayed_save(check, timeout):
            self.assertFalse(check())
            waits.append(timeout)
            ml.write_files()
            return check()

        self.ops.wait_until = delayed_save
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as activate,
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as move):
            disabled = self.change('set_mod_active', mod='A', active=False)
            self.assertFalse(disabled['active'])
            self.assertEqual(disk.read_text(), '# MO2\n+B\n-A\n')
            enabled = self.change('set_mod_active', mod='A', active=True)
            self.assertTrue(enabled['active'])
            moved = self.change('set_mod_priority', mod='A', priority=1)
        self.assertEqual(disk.read_text(), '# MO2\n+A\n+B\n')
        self.assertEqual(other_saved.read_bytes(), original_other)
        self.assertEqual(waits, [5000, 5000, 5000])
        self.assertEqual(activate.call_count, 2)
        move.assert_called_once_with('A', 1)
        for result in (disabled, enabled, moved):
            self.assertTrue(result['modlist_persisted'])
            self.assertEqual(result['verified_mod_files'], ['modlist.txt'])

    def test_early_wait_return_still_rechecks_disk(self):
        ml = self.organizer.ml
        ml.defer_save = True

        def saved_before_wait_returned(check, _timeout):
            self.assertFalse(check())
            ml.write_files()
            return False

        self.ops.wait_until = saved_before_wait_returned
        result = self.change('set_mod_active', mod='B', active=False)
        self.assertTrue(result['modlist_persisted'])
        self.assertFalse(result['active'])

    def test_missing_save_is_partial_and_keeps_the_native_change(self):
        ml = self.organizer.ml
        disk = self.root / 'profile/modlist.txt'
        saved = disk.read_bytes()
        ml.defer_save = True
        with (patch.object(ml, 'setPriority', wraps=ml.setPriority) as move,
              self.assertRaisesRegex(RuntimeError, 'saved modlist.txt was not confirmed') as failure):
            self.change('set_mod_priority', mod='A', priority=1)
        move.assert_called_once_with('A', 1)
        info = failure.exception.bridge_failure
        self.assertTrue(info['changes_may_have_occurred'])
        self.assertEqual(info['recovery_details']['stage'], 'verify-mod-save')
        self.assertFalse(info['recovery_details']['automatic_rollback_attempted'])
        backup = self.root / 'data/backups' / info['backup_id']
        self.assertTrue((backup / 'before.json').is_file())
        self.assertEqual(json.loads((backup / 'error.json').read_bytes())['backup_id'], info['backup_id'])
        self.assertEqual(ml.order, ['B', 'A'])
        self.assertEqual(disk.read_bytes(), saved)

    def test_successful_native_response_alone_does_not_confirm_a_move(self):
        with (patch.object(self.organizer.ml, 'setPriority', return_value=True) as move,
              self.assertRaisesRegex(RuntimeError, 'Observed mod order') as failure):
            self.change('set_mod_priority', mod='A', priority=1)
        move.assert_called_once_with('A', 1)
        self.assertTrue(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(self.organizer.ml.order, ['A', 'B'])

    def test_unrelated_change_after_poll_success_is_kept_and_not_confirmed(self):
        ml = self.organizer.ml

        def later_edit(check, _timeout):
            self.assertTrue(check())
            ml.active.discard('B')
            ml.write_files()
            return True

        self.ops.wait_until = later_edit
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
              self.assertRaisesRegex(RuntimeError, 'Observed mod order') as failure):
            self.change('set_mod_active', mod='A', active=False)
        toggle.assert_called_once_with('A', False)
        self.assertFalse(failure.exception.bridge_failure['recovery_details']['automatic_rollback_attempted'])
        self.assertFalse(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('B'))

    def test_profile_switch_in_native_callback_prevents_refresh(self):
        ml = self.organizer.ml
        original = ml.setActive
        other = self.root / 'other-profile'
        other.mkdir()
        other_saved = other / 'modlist.txt'
        other_saved.write_bytes(b'# Other profile\n')

        def switch(name, active):
            original(name, active)
            self.organizer.profilePath = lambda: str(other)

        self.ops.refresh = Mock()
        with (patch.object(ml, 'setActive', side_effect=switch),
              self.assertRaisesRegex(RuntimeError, 'Profile changed') as failure):
            self.change('set_mod_active', mod='A', active=False)
        self.ops.refresh.assert_not_called()
        self.assertTrue(failure.exception.bridge_failure['changes_may_have_occurred'])
        self.assertEqual(other_saved.read_bytes(), b'# Other profile\n')

    def test_noop_verifies_saved_state_without_calling_native_setters(self):
        ml = self.organizer.ml
        disk = self.root / 'profile/modlist.txt'
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as toggle,
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as move):
            self.assertTrue(self.change('set_mod_active', mod='A', active=True)['modlist_persisted'])
            self.assertTrue(self.change('set_mod_priority', mod='A', priority=0)['modlist_persisted'])
            disk.write_bytes(b'# MO2\n+B\n-A\n')
            with self.assertRaisesRegex(RuntimeError, 'Saved MO2 profile differs') as failure:
                self.change('set_mod_active', mod='A', active=True)
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
        toggle.assert_not_called()
        move.assert_not_called()

    def test_foreign_display_name_and_native_separator_order_are_supported(self):
        ml = self.organizer.ml
        foreign = self.organizer.createMod('internal-content')
        foreign.isForeign = lambda: True
        self.organizer.createMod('Group_separator')
        ml.order[:] = ['internal-content', 'A', 'Group_separator', 'B']
        ml.displayName = lambda name: 'Official Content' if name == 'internal-content' else name
        disk = self.root / 'profile/modlist.txt'

        def save():
            rows = ['*Official Content' if name == 'internal-content' else
                    ('+' if name in ml.active else '-') + name for name in reversed(ml.order)]
            disk.write_text('# MO2\n' + '\n'.join(rows) + '\n', encoding='utf-8')

        ml.write_files = save
        save()
        result = self.change('set_mod_priority', mod='Group_separator', priority=0)
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(ml.order, ['Group_separator', 'internal-content', 'A', 'B'])
        self.assertEqual(disk.read_text(), '# MO2\n+B\n+A\n*Official Content\n-Group_separator\n')
        with self.assertRaisesRegex(ValueError, 'regular MO2-managed'):
            self.change('set_mod_priority', mod='internal-content', priority=0)
        self.assertEqual(ml.order, ['Group_separator', 'internal-content', 'A', 'B'])

    def test_missing_modlist_refuses_before_native_setter(self):
        (self.root / 'profile/modlist.txt').unlink()
        with (patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle,
              self.assertRaisesRegex(RuntimeError, 'modlist.txt is unavailable') as failure):
            self.change('set_mod_active', mod='A', active=False)
        toggle.assert_not_called()
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])

    def cached_name_fixture(self):
        canonical = 'Where\u2019s Sample'
        alias = canonical.encode('utf-8').decode('cp1252')
        ml = self.organizer.ml
        mod = ml.mods.pop('B')
        (self.root / 'mods/B').rename(self.root / 'mods' / canonical)
        mod._name = canonical
        ml.mods[canonical] = mod
        ml.order[1] = canonical
        ml.active.remove('B')
        ml.active.add(canonical)
        ml.write_files()
        snapshot = self.ops.snapshot
        cached = [True]

        def cached_snapshot():
            state = snapshot()
            if cached[0]:
                row = state['mods'][1]
                row.update(name=alias, path=str(self.root / 'mods' / alias))
                state.pop('revision')
                state['revision'] = test_bridge.digest(json.dumps(state, sort_keys=True).encode())
            return state

        self.ops.snapshot = cached_snapshot
        return canonical, alias, cached

    def test_existing_cache_spelling_proof_survives_refresh(self):
        canonical, alias, cached = self.cached_name_fixture()

        def refresh():
            cached[0] = False

        self.ops.refresh = refresh
        result = self.change('set_mod_active', mod='A', active=False)
        self.assertTrue(result['modlist_persisted'])
        proof = self.ops.data / 'backups' / result['backup_id'] / 'metadata-identity-proof.json'
        evidence = json.loads(proof.read_bytes())['mod_aliases'][0]
        self.assertEqual((evidence['raw_name'], evidence['canonical_name']), (alias, canonical))
        self.assertFalse((self.root / 'mods' / alias).exists())
        self.assertTrue((self.root / 'mods' / canonical).is_dir())

    def test_unproved_cache_spelling_is_refused_before_setter(self):
        canonical, alias, _ = self.cached_name_fixture()
        disk = self.root / 'profile/modlist.txt'
        disk.write_text(disk.read_text(encoding='utf-8').replace(canonical, alias), encoding='utf-8')
        with (patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle,
              self.assertRaisesRegex(RuntimeError, 'unique saved profile entry') as failure):
            self.change('set_mod_active', mod='A', active=False)
        toggle.assert_not_called()
        self.assertFalse(failure.exception.bridge_failure['changes_may_have_occurred'])
