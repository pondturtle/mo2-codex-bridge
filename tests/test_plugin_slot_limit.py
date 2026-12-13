"""Full-plugin budget regression tests with simulated MO2 staging and saves."""
from pathlib import Path
from unittest.mock import patch

from test_operation_fixes import OperationFixture, plugin_bytes


class PluginSlotLimitTests(OperationFixture):
    def fill_slots(self, full_count, *, child_light, child_active=True):
        child = {'masters': ['Master.esm'], 'master': False, 'light': child_light}
        self.registry['A']['Child.esp'] = child
        (self.root / 'mods/A/Child.esp').write_bytes(plugin_bytes(**child))
        used = 1 + int(child_active and not child_light)  # Includes Master.esm.
        self.registry['B'] = {
            f'Full{index:03d}.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}
            for index in range(full_count - used)
        }
        self.refresh()
        if not child_active:
            self.organizer.pl.active.remove('Child.esp')
            self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        self.assertEqual(self.ops.dispatch('diagnostics', {})['full_plugins'], full_count)

    def staged_preview(self, **plugins):
        folder = Path(self.organizer.createMod('Staged').absolutePath())
        for name, light in plugins.items():
            (folder / name).write_bytes(plugin_bytes(light=light))
        snapshot_before = self.ops.snapshot()
        files_before = self.profile_files()
        result = self.ops.dispatch('preview_mod_replacement', {'mod': 'A', 'replacement': 'Staged'})
        self.assertEqual(self.ops.snapshot(), snapshot_before)
        self.assertEqual(self.profile_files(), files_before)
        self.assertFalse(self.ops.data.exists())
        return result

    def profile_files(self):
        return {path.name: path.read_bytes() for path in (self.root / 'profile').iterdir()}

    def test_preview_rejects_light_to_full_at_limit(self):
        self.fill_slots(254, child_light=True)
        result = self.staged_preview(**{'Child.esp': False})
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual([row['stage'] for row in result['blockers']], ['final'])
        self.assertIn('255 full plugins', result['blockers'][0]['reason'])
        self.assertIsNone(result['plugins'][0]['after'])

    def test_can_model_exactly_254_full_plugins(self):
        self.fill_slots(253, child_light=True)
        result = self.staged_preview(**{'Child.esp': False})
        self.assertEqual(result['status'], 'modeled', result['blockers'])
        self.assertFalse(result['plugins'][0]['after']['light'])
        self.assertTrue(result['plugins'][0]['after']['active'])

    def test_disabled_and_light_plugins_do_not_use_full_slots(self):
        self.fill_slots(254, child_light=True, child_active=False)
        result = self.staged_preview(**{'Child.esp': False, 'Added.esl': False, 'Light.esp': True})
        self.assertEqual(result['status'], 'modeled', result['blockers'])
        after = {row['after']['name']: row['after'] for row in result['plugins']}
        self.assertFalse(after['Child.esp']['active'])
        self.assertTrue(after['Added.esl']['light'])
        self.assertTrue(after['Light.esp']['light'])

    def test_preview_rejects_overflow_during_temporary_coexistence(self):
        self.fill_slots(254, child_light=False)
        result = self.staged_preview(**{'Child.esp': True, 'Added.esp': False})
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual([row['stage'] for row in result['blockers']], ['both_enabled'])
        self.assertIn('255 full plugins', result['blockers'][0]['reason'])

    def assert_staging_did_not_activate(self, action, staged_name, **params):
        self.write_fixture_archive()
        before = self.profile_files()
        other = self.root / 'other-profile'
        other.mkdir()
        for name, value in before.items():
            (other / name).write_bytes(value)
        old_plugin = self.root / 'mods/A/Child.esp'
        old_bytes = old_plugin.read_bytes()
        ml = self.organizer.ml
        with (patch.object(ml, 'setActive', wraps=ml.setActive) as set_active,
              patch.object(ml, 'setPriority', wraps=ml.setPriority) as set_priority,
              self.assertRaisesRegex(ValueError, '255 full plugins') as blocked):
            self.change(action, archive=str(self.archive), name=staged_name, **params)
        set_active.assert_not_called()
        set_priority.assert_not_called()
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active(staged_name))
        self.assertTrue((self.root / 'mods' / staged_name / 'options.ini').is_file())
        self.assertEqual(old_plugin.read_bytes(), old_bytes)
        after = self.profile_files()
        for name in ('plugins.txt', 'loadorder.txt'):
            self.assertEqual(after[name], before[name])
        self.assertEqual(after['modlist.txt'].splitlines()[1], f'-{staged_name}'.encode())
        self.assertEqual(after['modlist.txt'].splitlines()[2:], before['modlist.txt'].splitlines()[1:])
        self.assertEqual({path.name: path.read_bytes() for path in other.iterdir()}, before)
        failure = blocked.exception.bridge_failure
        self.assertTrue(failure['changes_may_have_occurred'])
        self.assertTrue((self.ops.data / 'backups' / failure['backup_id']).is_dir())

    def test_update_refuses_final_overflow_before_any_mod_setter(self):
        self.fill_slots(254, child_light=True)
        self.new_specs = {'Child.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.assert_staging_did_not_activate('update_archive', 'Staged', mod='A', activate_update=True)

    def test_update_refuses_temporary_overflow_before_any_mod_setter(self):
        self.fill_slots(254, child_light=False)
        self.new_specs = {
            'Child.esp': {'masters': ['Master.esm'], 'master': False, 'light': True},
            'Added.esp': {'masters': ['Master.esm'], 'master': False, 'light': False},
        }
        self.assert_staging_did_not_activate('update_archive', 'Staged', mod='A', activate_update=True)

    def test_install_refuses_potentially_active_new_full_plugin(self):
        self.fill_slots(254, child_light=False)
        self.new_specs = {'Added.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.assert_staging_did_not_activate('install_archive', 'Staged', active=True)

    def test_update_can_activate_exactly_254_full_plugins(self):
        self.fill_slots(253, child_light=True)
        self.new_specs = {'Child.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        self.write_fixture_archive()
        result = self.change('update_archive', mod='A', archive=str(self.archive), name='Staged', activate_update=True)
        self.assertTrue(result['active'])
        self.assertFalse(self.ops.is_active('A'))
        self.assertEqual(self.ops.dispatch('diagnostics', {})['full_plugins'], 254)
