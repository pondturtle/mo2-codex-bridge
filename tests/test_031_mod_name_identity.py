"""Verify Windows mod directory identities with synthetic organizers."""

import unittest
from unittest.mock import patch

import test_bridge
import test_operation_fixes as operation_fixtures
import test_order_recovery as recovery_fixtures
import test_profile_usage as usage_fixtures


class RoutineModIdentityTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def test_toggle_touches_only_exact_target_with_distinct_windows_neighbor(self):
        names = ('Straße', 'Strasse')
        ml = self.organizer.ml
        for name in names:
            mod = self.organizer.createMod(name)
            (self.root / 'mods' / mod.name() / 'test.txt').write_text(name, encoding='utf-8')
        ml.active.update(names)
        ml.write_files()
        saved = self.root / 'profile' / 'modlist.txt'

        with patch.object(ml, 'setActive', wraps=ml.setActive) as toggle:
            try:
                result = self.change('set_mod_active', mod='Strasse', active=False)
            except ValueError as error:
                self.fail(f'Distinct Windows mod directories blocked the exact toggle: {error}')

        toggle.assert_called_once_with('Strasse', False)
        self.assertTrue(result['modlist_persisted'])
        self.assertEqual(ml.active, {'A', 'B', 'Straße'})
        self.assertEqual(saved.read_text(encoding='utf-8').splitlines()[1:],
                         ['-Strasse', '+Straße', '+B', '+A'])
        for name in names:
            self.assertEqual((self.root / 'mods' / name / 'test.txt').read_text(encoding='utf-8'), name)

    def test_true_windows_case_alias_refuses_before_native_setter(self):
        ml = self.organizer.ml
        for name in ('Éxample', 'éXAMPLE'):
            self.organizer.createMod(name)
        saved = self.root / 'profile' / 'modlist.txt'
        before = saved.read_bytes()

        with patch.object(ml, 'setActive', wraps=ml.setActive) as toggle:
            with self.assertRaisesRegex(ValueError, 'identities are ambiguous'):
                self.change('set_mod_active', mod='Éxample', active=True)

        toggle.assert_not_called()
        self.assertEqual(saved.read_bytes(), before)


class SavedModIdentityTests(unittest.TestCase):
    setUp = usage_fixtures.ProfileUsageTests.setUp
    tearDown = usage_fixtures.ProfileUsageTests.tearDown
    saved = usage_fixtures.ProfileUsageTests.saved
    report = usage_fixtures.ProfileUsageTests.report
    row = usage_fixtures.ProfileUsageTests.row

    def test_profiles_report_two_distinct_native_mods_and_their_exact_states(self):
        for name in ('Straße', 'Strasse'):
            self.o.ml.mods[name] = usage_fixtures.NativeMod(self.o.mods_root, name)
        self.o.ml.active.add('Straße')
        self.saved('Current', '+A\n-OtherMod\n+Straße\n-Strasse\n'.encode('utf-8'))
        self.saved('Other', '-A\n+OtherMod\n-Straße\n+Strasse\n'.encode('utf-8'))
        for name, current, other in [('Straße', 'enabled', 'disabled'), ('Strasse', 'disabled', 'enabled')]:
            with self.subTest(mod=name):
                try:
                    result = self.report(name)
                except ValueError as error:
                    self.fail(f'Distinct Windows mod directories blocked the exact report: {error}')
                self.assertTrue(result['saved_usage_complete'])
                self.assertTrue(result['current_profile']['live_saved_agree'])
                self.assertEqual(result['current_profile']['saved']['state'], current)
                self.assertEqual(self.row(result, 'Other')['saved']['state'], other)

    def test_true_case_alias_in_saved_data_remains_unknown(self):
        self.saved('Other', '-A\n+Éxample\n-éXAMPLE\n'.encode('utf-8'))
        result = self.report()
        other = self.row(result, 'Other')['saved']
        self.assertFalse(result['saved_usage_complete'])
        self.assertEqual(other['state'], 'unknown')
        self.assertIn('duplicate or case-alias', other['reason'])


class OrderRestoreModIdentityTests(unittest.TestCase):
    setUp = recovery_fixtures.OrderRecoveryTests.setUp
    plan = recovery_fixtures.OrderRecoveryTests.plan

    def test_restore_does_not_conflate_distinct_windows_mods(self):
        recovery_fixtures.append_mod(self.before, 'Straße', active=True)
        recovery_fixtures.append_mod(self.before, 'Strasse')
        recovery_fixtures.append_mod(self.current, 'Straße')
        recovery_fixtures.append_mod(self.current, 'Strasse', active=True)

        try:
            plan = self.plan(plugin_files=lambda mod: [])
        except ValueError as error:
            self.fail(f'Distinct Windows mod directories blocked the exact restore plan: {error}')

        self.assertEqual(plan['mod_states'], [('Straße', True), ('Strasse', False)])
        self.assertEqual(plan['mod_order'], ['A', 'B', 'Straße', 'Strasse'])


class ProviderModIdentityTests(operation_fixtures.OperationFixture):
    def test_archive_install_distinguishes_neighbor_but_refuses_case_only_destination(self):
        self.organizer.createMod('Straße')
        ml = self.organizer.ml
        ml.setActive('Straße', True)
        original = self.root / 'mods' / 'Straße' / 'options.ini'
        original.write_bytes(b'original')
        archive = str(self.archive)

        try:
            result = self.change('install_archive', archive=archive, name='Strasse', active=False)
        except ValueError as error:
            self.fail(f'Distinct Windows mod directories blocked the exact install: {error}')

        self.assertTrue(result['installed'])
        self.assertEqual(self.install_calls, [(archive, 'Strasse')])
        self.assertEqual(ml.active, {'A', 'B', 'Straße'})
        self.assertEqual(original.read_bytes(), b'original')
        self.assertEqual((self.root / 'mods' / 'Strasse' / 'options.ini').read_bytes(), b'value=new\n')

        with self.assertRaisesRegex(ValueError, 'already exists'):
            self.change('install_archive', archive=archive, name='STRASSE', active=False)
        self.assertEqual(self.install_calls, [(archive, 'Strasse')])

    def test_preview_identifies_distinct_current_and_staged_plugin_providers(self):
        for name in ('Straße', 'Strasse'):
            self.organizer.createMod(name)
        ml = self.organizer.ml
        ml.setActive('Straße', True)
        self.registry['Straße'] = {'Shared.esp': {'masters': ['Master.esm'], 'master': False, 'light': False}}
        staged_path = self.provider_path('Strasse', 'Shared.esp')
        staged_path.write_bytes(operation_fixtures.plugin_bytes())
        self.refresh()
        self.organizer.pl.write_files()
        saved = {path.name: path.read_bytes() for path in (self.root / 'profile').iterdir()}
        before = self.ops.snapshot()

        try:
            result = self.ops.dispatch('preview_mod_replacement', {'mod': 'Straße', 'replacement': 'Strasse'})
        except ValueError as error:
            self.fail(f'Distinct Windows mod directories blocked the replacement preview: {error}')

        self.assertEqual(result['status'], 'modeled', result['blockers'])
        row, = result['plugins']
        self.assertEqual(row['before']['origin'], 'Straße')
        self.assertEqual(row['after']['origin'], 'Strasse')
        self.assertEqual(self.ops.snapshot(), before)
        self.assertEqual({path.name: path.read_bytes() for path in (self.root / 'profile').iterdir()}, saved)
