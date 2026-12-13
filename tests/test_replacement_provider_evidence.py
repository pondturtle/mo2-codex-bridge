"""Check replacement provider evidence with a disposable MO2 organizer."""
import os
from pathlib import Path
from unittest.mock import patch

from mo2_codex_bridge import managed_operations
from test_operation_fixes import OperationFixture, plugin_bytes


class ReplacementProviderEvidenceTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.new_specs = {name: dict(spec) for name, spec in self.registry['A'].items()}

    def preview(self, *, plugin=True):
        folder = Path(self.organizer.createMod('Staged').absolutePath())
        if plugin:
            (folder / 'Child.esp').write_bytes(plugin_bytes())
        return self.ops.dispatch('preview_mod_replacement', {'mod': 'A', 'replacement': 'Staged'})

    def update(self):
        self.write_fixture_archive()
        return self.change('update_archive', mod='A', archive=str(self.archive),
                           name='Updated', activate_update=True)

    def report_child_origin(self, label):
        report_origin = self.organizer.pl.origin
        origins = self.organizer.getFileOrigins
        self.organizer.pl.origin = lambda name: label if name == 'Child.esp' else report_origin(name)
        self.organizer.getFileOrigins = lambda name: [label] if name == 'Child.esp' else origins(name)

    def assert_unknown_child(self, result, reason):
        self.assertEqual(result['status'], 'blocked')
        child = next(row for row in result['plugins'] if row['before']['name'] == 'Child.esp')
        self.assertEqual(child['current_provider'], {'status': 'unknown', 'winner': None})
        self.assertIsNone(child['after'])
        self.assertTrue(any(row['stage'] == 'current_provider' and row['plugin'] == 'Child.esp'
                            and reason in row['reason'] for row in result['blockers']), result['blockers'])

    def test_data_origin_contradicted_when_resolved_to_higher_mod(self):
        self.registry['B'] = {'Child.esp': dict(self.registry['A']['Child.esp'])}
        self.refresh()
        self.organizer.pl.write_files()
        self.assertEqual(Path(self.organizer.resolvePath('Child.esp')), self.root / 'mods/B/Child.esp')
        self.report_child_origin('Data')
        self.assert_unknown_child(self.preview(), 'outside the indexed provider folder')

    def test_update_refuses_data_contradiction_after_disabled_staging(self):
        self.report_child_origin('Data')
        saved = {name: (self.root / 'profile' / name).read_bytes() for name in ('plugins.txt', 'loadorder.txt')}
        with (patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle,
              patch.object(self.organizer.ml, 'setPriority', wraps=self.organizer.ml.setPriority) as move):
            with self.assertRaisesRegex(ValueError, 'current winning file for Child.esp') as failure:
                self.update()
            toggle.assert_not_called()
            move.assert_not_called()
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('Updated'))
        self.assertEqual(failure.exception.recovery_details['stage'], 'verify-staged-plugin-activation')
        self.assertTrue(failure.exception.bridge_failure['changes_may_have_occurred'])
        for name, contents in saved.items():
            self.assertEqual((self.root / 'profile' / name).read_bytes(), contents)

    def test_retiring_physical_plugin_is_checked_when_omitted_from_replacement(self):
        self.report_child_origin('Data')
        self.assert_unknown_child(self.preview(plugin=False), 'outside the indexed provider folder')
        self.new_specs.clear()
        with self.assertRaisesRegex(ValueError, 'current winning file for Child.esp'):
            self.update()
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('Updated'))

    def test_consistent_game_data_provider_can_be_replaced(self):
        self.provider_path('A', 'Child.esp').rename(self.provider_path('Data', 'Child.esp'))
        self.available['Child.esp']['origin'] = 'Data'
        result = self.preview()
        self.assertEqual(result['status'], 'modeled', result['blockers'])
        child = result['plugins'][0]
        self.assertEqual(child['current_provider'], {'status': 'observed', 'winner': 'Data'})
        self.assertEqual(child['after']['origin'], 'Staged')

    def test_consistent_overwrite_provider_keeps_priority(self):
        self.provider_path('Overwrite', 'Child.esp').write_bytes(plugin_bytes())
        self.available['Child.esp']['origin'] = 'Overwrite'
        result = self.preview()
        self.assertEqual(result['status'], 'modeled', result['blockers'])
        self.assertEqual(result['plugins'][0]['after']['origin'], 'Overwrite')

    def test_disabled_provider_is_unknown_even_if_both_apis_agree(self):
        self.organizer.ml.setActive('B', False)
        self.provider_path('B', 'Child.esp').write_bytes(plugin_bytes())
        self.available['Child.esp']['origin'] = 'B'
        self.assert_unknown_child(self.preview(), 'unknown or disabled')

    def test_managed_provider_accepts_proven_case_alias(self):
        if os.name == 'nt':
            self.organizer.resolvePath = lambda name: str(self.provider_path('A', name.upper()))
        self.report_child_origin('a')
        result = self.preview()
        self.assertEqual(result['status'], 'modeled', result['blockers'])
        self.assertEqual(result['plugins'][0]['current_provider'], {'status': 'observed', 'winner': 'a'})

    def test_missing_physical_plugin_makes_origin_unknown(self):
        self.provider_path('A', 'Child.esp').unlink()
        result = self.preview()
        self.assertEqual(result['status'], 'blocked')
        self.assertEqual(result['plugins'][0]['current_provider'], {'status': 'unknown', 'winner': None})

    def test_provider_changes_after_placement_before_enable(self):
        set_priority = self.organizer.ml.setPriority
        resolve_path = self.organizer.resolvePath

        def place(name, priority):
            result = set_priority(name, priority)
            self.organizer.resolvePath = lambda plugin: str(self.provider_path('B', plugin)) if plugin == 'Child.esp' else resolve_path(plugin)
            return result

        self.organizer.ml.setPriority = place
        with patch.object(self.organizer.ml, 'setActive', wraps=self.organizer.ml.setActive) as toggle:
            with self.assertRaisesRegex(ValueError, 'current winning file for Child.esp'):
                self.update()
            toggle.assert_not_called()
        self.assertTrue(self.ops.is_active('A'))
        self.assertFalse(self.ops.is_active('Updated'))

    def test_provider_changes_after_enable_before_previous_is_disabled(self):
        set_active = self.organizer.ml.setActive
        resolve_path = self.organizer.resolvePath

        def toggle(name, active):
            result = set_active(name, active)
            if name == 'Updated' and active:
                self.organizer.resolvePath = lambda plugin: str(self.provider_path('B', plugin)) if plugin == 'Child.esp' else resolve_path(plugin)
            return result

        self.organizer.ml.setActive = toggle
        with self.assertRaisesRegex(ValueError, 'current winning file for Child.esp'):
            self.update()
        self.assertTrue(self.ops.is_active('A'))
        self.assertTrue(self.ops.is_active('Updated'))

    def test_intermediate_priority_drift_cannot_change_final_winner(self):
        self.organizer.ml.setPriority('B', 0)
        self.registry['B'] = {'Child.esp': dict(self.registry['A']['Child.esp'])}
        self.refresh()
        self.organizer.pl.write_files()
        self.assertEqual(self.organizer.pl.origin('Child.esp'), 'A')
        save_plugins = managed_operations._save_plugins

        def move_during_save(change):
            result = save_plugins(change)
            if self.ops.is_active('A') and self.ops.is_active('Updated'):
                self.organizer.ml.setPriority('Updated', 0)
            return result

        with patch.object(managed_operations, '_save_plugins', side_effect=move_during_save):
            with self.assertRaisesRegex(RuntimeError, 'priority changed before previous version deactivation'):
                self.update()
        self.assertEqual(self.organizer.ml.order, ['Updated', 'B', 'A'])
        self.assertTrue(self.ops.is_active('A'))
        self.assertTrue(self.ops.is_active('Updated'))
        self.assertEqual(self.organizer.pl.origin('Child.esp'), 'A')
