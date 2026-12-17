"""Disposable comparisons of batched reads, indeterminate facts and passive profile discovery."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_profile_usage as fixture
import test_native_backups as backup
from mo2_codex_bridge import native_backups, profile_usage as usage
from mo2_codex_bridge.operations import Operations


class BackupFilters(unittest.TestCase):
    def setUp(self):
        mod = backup.FakeMod
        self.o = backup.FakeOrganizer([
            mod('A'), mod('A_backup', backup=True), mod('A_backup02', backup=True),
            mod('Other'), mod('OTHER_backup', backup=True), mod('Missing_backup', backup=True),
            mod('Unrelated_backup', backup=True)])
        self.filters = ['Other', 'A', 'Missing', 'Empty']

    def browse(self, **params):
        return native_backups.browse_native_mod_backups(self.o, params)

    def test_batch_is_sorted_union_with_two_fresh_reads_and_one_page_budget(self):
        with patch.object(native_backups, '_associate', wraps=native_backups._associate) as associate:
            first = self.browse(mods=self.filters, limit=2)
            self.assertEqual(self.o.list.calls.count(('allMods',)), 2)
            self.assertEqual(associate.call_count, 2)
            self.assertEqual([x['matched_backups'] for x in first['filters']], [1, 2, 1, 0])
            self.assertEqual([x['status'] for x in first['filters']], ['resolved'] * 2 + ['unresolved'] * 2)
            self.assertEqual((first['matched_backups'], first['next_offset']), (4, 2))
            second = self.browse(mods=self.filters, limit=2, offset=first['next_offset'],
                                 expected_inventory_revision=first['inventory_revision'])
            self.assertEqual(self.o.list.calls.count(('allMods',)), 4)
            self.assertIsNone(second['next_offset'])
        rows = first['backups'] + second['backups']
        self.assertEqual([r['matched_mod'] for r in rows], ['A', 'A', 'Missing', 'Other'])
        for name in self.filters:
            single = self.browse(mod=name)
            self.assertEqual(single['inventory_revision'], first['inventory_revision'])
            self.assertEqual([dict(r, matched_mod=name) for r in single['backups']],
                             [r for r in rows if r['matched_mod'] == name])

    def test_unselected_metadata_change_invalidates_whole_batch(self):
        hidden = self.o.list.mods['Unrelated_backup']
        revision = self.browse(mods=self.filters)['inventory_revision']
        hidden.values['isBackup'] = False
        with self.assertRaisesRegex(ValueError, 'between pages'):
            self.browse(mods=self.filters, expected_inventory_revision=revision)
        hidden.isBackup = Mock(side_effect=[False, True])
        with self.assertRaisesRegex(RuntimeError, 'changed during'):
            self.browse(mods=self.filters, limit=1)

    def test_invalid_batch_refuses_before_native_access(self):
        for mods in ([], 'A', None, [1], ['A', 'a'], ['\ud800'], ['A\n'], list('ABCDEFGHI')):
            with self.subTest(mods=mods), self.assertRaises(ValueError):
                self.browse(mods=mods)
        with self.assertRaises(ValueError):
            self.browse(mod='A', mods=['Other'])
        self.assertEqual(self.o.calls, [])


class ProfileComparisons(unittest.TestCase):
    setUp = fixture.ProfileUsageTests.setUp
    tearDown = fixture.ProfileUsageTests.tearDown
    saved = fixture.ProfileUsageTests.saved
    report = fixture.ProfileUsageTests.report

    def batch(self, *targets):
        return Operations.mod_profile_usage(self.ops, {'mods': list(targets or ('A', 'OtherMod'))}, None)

    def test_shared_scan_matches_single_reports_without_removal_authority(self):
        self.saved('Same', b'-A\n+OtherMod\n')
        with (patch.object(usage, '_read_saved', wraps=usage._read_saved) as reads,
              patch.object(usage, '_saved_entries', wraps=usage._saved_entries) as parse,
              patch.object(self.o.ml, 'allMods', wraps=self.o.ml.allMods) as mods,
              patch.object(usage.os, 'scandir', wraps=usage.os.scandir) as scan,
              patch.object(usage, '_removal_scope', side_effect=AssertionError)):
            result = self.batch('OtherMod', 'A')
        self.assertEqual((mods.call_count, scan.call_count, reads.call_count, parse.call_count), (1, 1, 3, 2))
        self.assertEqual(self.o.resolve_calls, ['A.esp', 'Dep.esp'])
        self.assertEqual(len(self.o.pl.calls), 4)
        self.assertEqual(result['profiles'], ['Current', 'Other', 'Same'])
        self.assertEqual(result['current_profile'], 'Current')
        self.assertNotIn('removal_scope', json.dumps(result))
        self.assertEqual([row['mod'] for row in result['results']], ['OtherMod', 'A'])
        for row in result['results']:
            single = self.report(row['mod'])
            self.assertEqual(row['saved_states'], [p['saved']['state'] for p in single['profiles']])
            self.assertEqual(row['current_active_plugins'], single['current_active_plugins'])
            self.assertTrue(row['saved_usage_complete'])
            self.assertTrue(row['live_saved_agree'])
            self.assertEqual(single['removal_scope'], usage.capture_removal_scope(self.ops, row['mod']))

    def test_unknowns_stay_local_to_the_affected_targets_and_fresh_reads(self):
        self.saved('Other', b'+a\n-OtherMod\n')
        a, b = self.batch()['results']
        self.assertEqual(a['saved_states'], ['enabled', 'unknown'])
        self.assertIn('Other', a['saved_errors'])
        self.assertEqual(b['saved_states'], ['disabled', 'disabled'])
        self.assertTrue(b['saved_usage_complete'])
        self.saved('Other', b'*A\n')
        a, b = self.batch()['results']
        self.assertIn('foreign', a['saved_errors']['Other'])
        self.assertEqual(b['saved_states'][1], 'absent')
        self.saved('Other', b'+A\n-A\n')
        for row in self.batch()['results']:
            self.assertFalse(row['saved_usage_complete'])
            self.assertIn('duplicate', row['saved_errors']['Other'])

    def test_alias_against_an_unselected_saved_row_is_not_missed(self):
        name = 'Caf\u00e9'
        self.o.ml.mods[name] = fixture.NativeMod(self.o.mods_root, name)
        self.saved('Other', '+Caf\u00c3\u00a9\n'.encode())
        a, b = self.batch('A', name)['results']
        self.assertTrue(a['saved_usage_complete'])
        self.assertIn('encoding alias', b['saved_errors']['Other'])

    def test_unknown_activation_or_origin_conflict_does_not_confirm_a_provider(self):
        self.o.pl.origins['A.esp'] = 'OtherMod'
        a, b = [r['current_active_plugins'] for r in self.batch()['results']]
        self.assertEqual((a['status'], b['status']), ('unknown', 'partial'))
        self.assertIn('disagree', b['unknown'][0]['reason'])
        self.o.pl.origins['A.esp'] = 'A'
        with patch.object(self.o.pl, 'state', side_effect=[1, None, 0]):
            a, b = [r['current_active_plugins'] for r in self.batch()['results']]
        self.assertFalse(a['provided_by_mod'][0]['dependents_complete'])
        self.assertEqual(b['status'], 'unknown')

    def test_output_limits_are_shared_and_truncation_is_visible(self):
        with patch.object(usage, 'MAX_REPORTED_PLUGINS', 1), patch.object(usage, 'MAX_DEPENDENTS', 0):
            a, b = [r['current_active_plugins'] for r in self.batch()['results']]
        self.assertFalse(a['provided_by_mod'][0]['dependents_complete'])
        self.assertEqual(b['status'], 'unknown')
        self.assertTrue(b['unknown_truncated'])

    def test_missing_native_mod_never_becomes_confirmed_disabled(self):
        self.ops.m.ModState.EXISTS = 2
        with patch.object(self.o.ml, 'state', side_effect=lambda n: 3 if n == 'A' else 0):
            a, b = self.batch()['results']
            self.assertEqual(a['live_state'], 'enabled')
            self.assertEqual(b['live_state'], 'unknown')
            self.assertIsNone(b['live_saved_agree'])
            self.assertEqual(self.report('OtherMod')['removal_scope']['status'], 'unavailable')

    def test_unavailable_origin_and_unsafe_mod_roots_prevent_confirmation(self):
        self.o.pl.origins['Dep.esp'] = None
        a, b = [r['current_active_plugins'] for r in self.batch()['results']]
        self.assertFalse(a['provided_by_mod'][0]['dependents_complete'])
        self.assertEqual(b['status'], 'unknown')
        with patch.object(self.o, 'modsPath', return_value='') as root, \
                patch.object(self.o, 'pluginList', side_effect=AssertionError):
            for row in self.batch()['results']:
                self.assertEqual(row['current_active_plugins']['status'], 'unknown')
            root.assert_called_once_with()

    def test_aggregate_read_limit_and_profile_switch(self):
        with patch.object(usage, 'MAX_TOTAL_BYTES', 1):
            for row in self.batch()['results']:
                self.assertEqual(row['saved_states'], ['unknown', 'unknown'])
        with patch.object(self.o, 'profileName', side_effect=['Current', 'Other']), self.assertRaisesRegex(
                ValueError, 'profile changed'):
            self.batch()

    def test_invalid_or_nonregular_batch_has_no_partial_result(self):
        with patch.object(usage, '_read_saved', side_effect=AssertionError):
            for mods in (None, 'A', [], list('ABCDEFGHI'), ['A', 'a'], ['A', None], ['A', 'Missing'],
                         ['a'], ['CON'], ['\ud800'], ['../A']):
                with self.subTest(mods=mods), self.assertRaises(ValueError):
                    usage.report_mod_profile_usage(self.ops, {'mods': mods})
            with self.assertRaises(ValueError):
                usage.report_mod_profile_usage(self.ops, {'mods': ['A'], 'mod': 'A'})
            self.o.ml.mods['OtherMod'].flags.add('backup')
            with self.assertRaises(ValueError):
                self.batch()


class IsolationEvidence(unittest.TestCase):
    tearDown = fixture.ProfileUsageTests.tearDown
    saved = fixture.ProfileUsageTests.saved

    def setUp(self):
        fixture.ProfileUsageTests.setUp(self)
        self.file = Path(self.o.profilePath()) / 'settings.ini'
        self.file.write_bytes(b'[General]\r\nLocalSettings=true\r\nLocalSaves=false\r\n')
        self.o.profile = Mock(return_value=SimpleNamespace(
            name=self.o.profileName, absolutePath=self.o.profilePath,
            localSavesEnabled=Mock(return_value=True), localSettingsEnabled=Mock(side_effect=AssertionError),
            absoluteIniFilePath=Mock(side_effect=AssertionError)))

    def profiles(self, **params):
        return Operations.profiles(self.ops, params, None)

    def test_opt_in_only_reports_passive_flags_and_real_live_disagreement(self):
        before = {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()}
        with patch.object(usage, '_read_saved', side_effect=AssertionError):
            result = self.profiles()
        self.assertEqual(result['profiles'], ['Current', 'Other'])
        self.assertNotIn('isolation', result)
        self.o.profile.assert_not_called()
        result = self.profiles(isolation=True)
        self.assertTrue(result['discovery']['complete'])
        self.assertEqual(result['shared_within_instance'], ['Mods', 'Overwrite'])
        active, other = result['isolation']
        self.assertEqual(active, {'name': 'Current', 'local_settings': True, 'local_saves': False,
                                  'live_local_saves': True})
        self.assertIsNone(other['local_settings'])
        self.assertIsNone(other['local_saves'])
        self.assertNotIn('live_local_saves', other)
        self.assertIn('reason', other)
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.rglob('*') if p.is_file()})

    def test_missing_duplicate_or_malformed_flags_never_infer_defaults(self):
        for data, expected in ((b'LocalSettings=false\nLocalSaves=true', (False, True)),
                               (b'LocalSettings=1\nLocalSaves=true', (None, True)),
                               (b'LocalSettings=true\nLOCALSETTINGS=false\nLocalSaves=false', (None, False)),
                               (b'LocalSettings=true\nLocalSaves=true\nLocalSaves=true', (True, None)),
                               (b'Local%53ettings=true\nLocalSaves=false', (None, None)),
                               (b'LocalSettings=true\nOther=\\\nLocalSaves=true', (None, None)),
                               (b'\xff', (None, None))):
            with self.subTest(data=data):
                self.file.write_bytes(b'[General]\n' + data)
                row = self.profiles(isolation=True)['isolation'][0]
                self.assertEqual((row['local_settings'], row['local_saves']), expected)

    def test_linked_or_unreadable_directory_does_not_trigger_a_settings_read(self):
        (self.o.profile_root / 'Missing').mkdir()
        with patch.object(usage, '_profile_directories',
                          return_value=[('Current', False), ('Missing', False), ('Other', True)]), \
                patch.object(usage, '_read_saved', wraps=usage._read_saved) as read:
            result = self.profiles(isolation=True)
        self.assertFalse(result['discovery']['complete'])
        self.assertEqual(len(result['discovery']['skipped']), 2)
        self.assertEqual(result['profiles'], ['Current'])
        self.assertEqual([c.args[0] for c in read.call_args_list], [self.file])

    def test_hardlinked_or_oversized_flags_are_unknown_before_open(self):
        original = usage._safe_stat

        def linked(path, directory=False):
            if path == self.file:
                return SimpleNamespace(st_nlink=2)
            return original(path, directory)

        for guard in (patch.object(usage, '_safe_stat', linked), patch.object(usage, 'MAX_SETTINGS_BYTES', 1)):
            with guard, patch.object(usage, '_read_saved', side_effect=AssertionError):
                row = self.profiles(isolation=True)['isolation'][0]
                self.assertIsNone(row['local_settings'])
                self.assertIsNone(row['local_saves'])

    def test_limits_unknown_native_flag_and_stale_identity(self):
        with patch.object(usage, 'MAX_PROFILE_ENTRIES', 1):
            result = self.profiles(isolation=True)
            self.assertFalse(result['discovery']['complete'])
            self.assertFalse(result['profiles'])
        self.o.profile.return_value.localSavesEnabled.return_value = 1
        self.assertIsNone(self.profiles(isolation=True)['isolation'][0]['live_local_saves'])
        with patch.object(self.o, 'profileName', side_effect=['Current', 'Other']), self.assertRaises(ValueError):
            self.profiles(isolation=True)
        with patch.object(self.o, 'profilePath', return_value=''), self.assertRaises(ValueError):
            self.profiles()

    def test_params_never_select_another_profile(self):
        for params in ({'profile': 'Other'}, {'isolation': 1}, {'isolation': None}):
            with self.assertRaises(ValueError):
                self.profiles(**params)
        self.o.profile.assert_not_called()
