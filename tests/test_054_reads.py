"""0.5.4 read contracts, using an offline MO2 model and disposable files."""

from enum import Enum, IntFlag
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_046_continuations
import test_051_reads
import test_rc3_agent_reads


class ModState(IntFlag):
    EXISTS = 1
    ACTIVE = 2
    EMPTY = 4
    ESSENTIAL = 8


class TrackedState(Enum):
    TRACKED_TRUE = 1
    TRACKED_FALSE = 0
    TRACKED_UNKNOWN = 2


class FocusedReadTests(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def flags(self, **params):
        query = {'kind': 'mods', 'exact': 'A', 'include_mod_flags': True, **params}
        return self.inspect('inventory', query)['items'][0]

    def native(self):
        self.ops.m.ModState = ModState
        self.ops.m.TrackedState = TrackedState
        model = self.organizer.ml
        model.state = Mock(side_effect=lambda n: ModState.EXISTS | (
            ModState.ACTIVE | ModState.EMPTY if n == 'A' else ModState.ESSENTIAL))
        mod = model.mods['A']
        mod.newestVersion = Mock(return_value=test_051_reads.Version(2))
        mod.trackedState = Mock(return_value=TrackedState.TRACKED_TRUE)
        ignored = test_051_reads.Version(2)
        ignored.displayString = lambda: 'v2.00'
        mod.ignoredVersion = Mock(return_value=ignored)
        return mod

    def test_exact_and_group_flags_use_one_state_and_one_version_observation(self):
        mod = self.native()
        with patch.object(self.ops, 'snapshot', side_effect=AssertionError):
            a, b = self.inspect('inventory', dict(kind='mods', names=['A', 'B'], compact=True,
                                   include_mod_flags=True, native_details=True))['items']
        self.assertEqual(self.organizer.ml.state.call_count, 2)
        for getter in (mod.newestVersion, mod.ignoredVersion, mod.trackedState):
            getter.assert_called_once_with()
        self.assertEqual(a['ignored_version'], 'v2.00')
        self.assertEqual(a['latest_known_version'], '2.0')
        self.assertIs(a['ignores_latest'], True)  # Native equality despite different text.
        self.assertIs(a['tracked'], True)
        self.assertIs(a['mo2_empty'], True)
        self.assertIs(a['mo2_essential'], False)
        self.assertIs(a['active'], True)
        self.assertIs(b['mo2_essential'], True)
        self.assertIs(b['active'], False)
        self.assertIs(b['mo2_empty'], False)
        self.assertIsNone(b['tracked'])
        self.assertNotIn('path', b)
        self.assertEqual(self.flags()['ignored_version'], 'v2.00')

    def test_flags_are_optional_and_default_rows_and_revisions_stay_unchanged(self):
        mod = self.native()
        standard = self.inspect('inventory', dict(kind='mods', exact='A'))
        before = self.ops.snapshot()
        for row in (standard['items'][0], self.inspect('inventory', dict(kind='mods', exact='A',
                native_details=True))['items'][0], before['mods'][0]):
            self.assertFalse(set(row) & {'tracked', 'ignored_version', 'ignores_latest', 'mo2_empty', 'mo2_essential'})
        mod.ignoredVersion.assert_not_called()
        mod.trackedState.assert_not_called()
        self.flags()
        self.assertEqual(standard, self.inspect('inventory', dict(kind='mods', exact='A', include_mod_flags=False)))
        self.assertEqual(before, self.ops.snapshot())

    def test_native_unknowns_and_false_are_distinct(self):
        first = self.flags()
        for field in ('tracked', 'ignored_version', 'ignores_latest', 'mo2_empty', 'mo2_essential'):
            self.assertIsNone(first[field])
        mod = self.native()
        mod.ignoredVersion.return_value = test_051_reads.Version(1)
        for state, expected in ((TrackedState.TRACKED_FALSE, False), (TrackedState.TRACKED_UNKNOWN, None),
                                (1, None), (True, None), (None, None)):
            mod.trackedState.return_value = state
            row = self.flags()
            self.assertIs(row['tracked'], expected)
            self.assertIs(row['ignores_latest'], False)
        mod.ignoredVersion.return_value = test_051_reads.Version()
        self.assertIsNone(self.flags()['ignored_version'])
        mod.newestVersion.return_value = test_051_reads.Version()
        self.assertIsNone(self.flags()['ignores_latest'])
        mod.ignoredVersion.side_effect = RuntimeError('private metadata')
        mod.trackedState.side_effect = RuntimeError('private metadata')
        row = self.flags()
        self.assertIsNone(row['tracked'])
        self.assertIsNone(row['ignores_latest'])
        self.assertNotIn('private metadata', str(row))

    def test_unsafe_ignored_text_and_special_rows(self):
        mod = self.native()
        mod.ignoredVersion.return_value.displayString = lambda: 'https://private.invalid'
        self.assertIsNone(self.flags()['ignored_version'])
        for getter in ('isSeparator', 'isForeign', 'isOverwrite'):
            with patch.object(mod, getter, return_value=True):
                row = self.flags()
                self.assertIsNone(row['tracked'])
                self.assertIsNone(row['ignored_version'])
                self.assertIsNone(row['ignores_latest'])

    def test_absent_mod_flags_and_unreliable_versions_stay_unknown(self):
        class BrokenVersion(test_051_reads.Version):
            def __eq__(self, other):
                raise ValueError('unsupported comparison')

        mod = self.native()
        mod.ignoredVersion.return_value = BrokenVersion(2)
        mod.newestVersion.return_value = BrokenVersion(2)
        self.organizer.ml.state.side_effect = lambda name: ModState(0)
        row = self.flags(native_details=True)
        self.assertIsNone(row['mo2_empty'])
        self.assertIsNone(row['mo2_essential'])
        self.assertIsNone(row['ignores_latest'])
        mod.ignoredVersion.return_value = test_051_reads.Version()
        self.assertIs(self.flags()['ignores_latest'], False)
        mod.newestVersion.return_value = test_051_reads.Version()
        self.assertIsNone(self.flags(native_details=True)['latest_known_version'])

    def test_flag_filters_and_profile_drift(self):
        for bad in (dict(kind='mods', search='A'), dict(kind='plugins', exact='Child.esp'),
                    dict(kind='mods', query='A'), dict(kind='mods', version_leads=True)):
            with self.assertRaises(ValueError):
                self.ops.dispatch('inventory', dict(bad, include_mod_flags=True))
        for value in (1, 'true', None):
            with self.assertRaises(ValueError):
                self.ops.dispatch('inventory', dict(kind='mods', exact='A', include_mod_flags=value))
        mod = self.native()
        mod.trackedState.side_effect = lambda: setattr(self.organizer, 'profileName', lambda: 'Other')
        with self.assertRaisesRegex(ValueError, 'profile changed'):
            self.ops.dispatch('inventory', dict(kind='mods', exact='A', include_mod_flags=True))

    def test_compact_diagnostics_preserves_types_counts_and_impact_in_one_pass(self):
        pl = self.organizer.pl
        pl.masters = lambda name: (['Missing' + str(i) + '.esm' for i in range(24)] +
                                   ['Child.esp'] if name == 'Child.esp' else [])
        params = dict(plugin='Child.esp', include_slot_budget=True)
        full = self.inspect('diagnostics', params)
        with patch.object(self.ops, '_plugin_rows', wraps=self.ops._plugin_rows) as rows:
            summary = self.inspect('diagnostics', dict(params, compact=True))
            rows.assert_called_once_with(diagnostics_only=True)
        self.assertEqual(summary['problem_counts'], {'missing_or_disabled_master': 24, 'self_dependency': 1})
        self.assertEqual(summary['problem_count'], 25)
        self.assertEqual(summary['problems_omitted'], 22)
        self.assertEqual(summary['problems'], full['problems'][:2] + full['problems'][-1:])
        self.assertTrue(summary['compact'])
        for k in ('impact', 'limits', 'slot_budget', 'full_plugins', 'light_plugins'):
            self.assertEqual(summary[k], full[k])
        self.assertNotIn('compact', full)
        self.assertEqual(self.inspect('diagnostics', dict(params, compact=False)), full)
        self.assertLess(len(str(summary)), len(str(full)))

    def test_compact_preserves_uncertainty_and_bounds_each_type(self):
        common = dict(priority=0, masters=[], light=False)
        plugins = [dict(common, name=str(i) + '.esp', active=True) for i in range(255)]
        plugins.extend(dict(common, name='X' + str(i) + '.esp', activation_unknown=True,
                            active=False, header_unknown=True) for i in range(8))
        with patch.object(self.ops, '_plugin_rows', return_value=plugins):
            data = self.inspect('diagnostics', dict(compact=True, include_slot_budget=True))
        self.assertTrue(data['incomplete'])
        self.assertEqual(data['unknown_header_count'], 8)
        self.assertEqual(data['unknown_activation_count'], 8)
        self.assertIsNone(data['slot_budget'])
        self.assertEqual(data['problem_counts'], {'plugin_header_unknown': 8, 'activation_unknown': 8,
                                                  'full_plugin_limit': 1})
        self.assertEqual(len(data['problems']), 5)
        self.assertIn({'type': 'full_plugin_limit', 'count': 255}, data['problems'])
        self.assertEqual(data['problems_omitted'], 12)

    def test_compact_clean_invalid_and_unverified(self):
        result = self.inspect('diagnostics', dict(compact=True))
        self.assertEqual((result['problem_counts'], result['problem_count'], result['problems_omitted']), ({}, 0, 0))
        with patch.object(self.ops, '_plugin_rows', side_effect=AssertionError):
            for bad in (1, 'true', None):
                with self.assertRaises(ValueError):
                    self.ops.dispatch('diagnostics', dict(compact=bad))
            self.ops._priority_index_unverified = True
            result = self.inspect('diagnostics', dict(compact=True, include_slot_budget=True))
            self.assertTrue(result['incomplete'])
            self.assertIsNone(result['slot_budget'])
            self.assertEqual(result['problem_counts'], {'priority_index_unverified': 1})

    def test_duplicate_unreferenced_plugin_cannot_return_clean_or_inflated_counts(self):
        pl = self.organizer.pl
        pl.order.append('Child.esp')
        for compact in (True, False):
            result = self.inspect('diagnostics', dict(compact=compact, include_slot_budget=True))
            self.assertTrue(result['incomplete'])
            self.assertEqual(result['duplicate_plugin_count'], 1)
            for k in ('full_plugins', 'light_plugins', 'slot_budget'):
                self.assertIsNone(result[k])
            self.assertIn({'type': 'duplicate_plugin', 'plugin': 'Child.esp'}, result['problems'])
        with self.assertRaisesRegex(ValueError, 'Ambiguous'):
            self.ops.dispatch('diagnostics', {'plugin': 'Master.esm'})

    def test_unavailable_game_and_duplicate_master_preserve_warning(self):
        pl = self.organizer.pl
        pl.order.append('MASTER.ESM')
        pl.active.add('MASTER.ESM')
        with patch.object(self.organizer, 'managedGame', side_effect=RuntimeError('game unavailable')):
            result = self.inspect('diagnostics', dict(compact=True, include_slot_budget=True))
        self.assertFalse(result['plugin_limits_checked'])
        # The fixture cannot confirm an uppercase extension. Both warnings survive.
        self.assertEqual(result['problem_counts'], {'ambiguous_master': 1, 'plugin_header_unknown': 1})
        self.assertEqual(result['duplicate_plugin_count'], 1)
        self.assertIsNone(result['slot_budget'])
        self.assertTrue(result['incomplete'])

    def test_diagnostics_detects_profile_game_or_index_change(self):
        def read_after(change):
            saved = self.ops._plugin_rows
            def changing(**params):
                rows = saved(**params)
                change()
                return rows
            with patch.object(self.ops, '_plugin_rows', side_effect=changing):
                with self.assertRaisesRegex(ValueError, 'changed'):
                    self.ops.dispatch('diagnostics', dict(compact=True, include_slot_budget=True))
        with patch.object(self.organizer, 'profileName', return_value='Test') as current:
            read_after(lambda: setattr(current, 'return_value', 'Other'))
        with patch.object(self.organizer, 'profilePath', return_value='first') as path:
            read_after(lambda: setattr(path, 'return_value', 'second'))
        with patch.object(self.organizer, 'managedGame', return_value=self.organizer.managedGame()) as game:
            read_after(lambda: setattr(game.return_value, 'gameShortName', lambda: 'Skyrim'))
        read_after(self.ops.conflict_scans.invalidate)


class ExactWinnerTests(unittest.TestCase):
    setUp = test_046_continuations.CursorTests.setUp
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def test_scalar_lost_leaf_profile_or_activation_disallows_winner(self):
        file = self.own / 'a.dds'
        owner = self.organizer
        def moved():
            file.rename(file.with_suffix('.moved'))
        def switched():
            owner.profileName = lambda: 'Other'
        def disabled():
            owner.ml.active.discard('B')
        for change in (moved, switched, disabled, self.ops.conflict_scans.invalidate):
            for grouped in (False, True):
                with self.subTest(change=change.__name__, grouped=grouped):
                    file.touch()
                    owner.profileName = lambda: 'Test'
                    owner.ml.active.add('B')
                    def index(directory, accept):
                        accept(SimpleNamespace(filePath=str(file), origins=['B'], archive=''))
                        change()
                    owner.findFileInfos = index
                    data = self.inspect('file_conflict', {'paths': [file.name]} if grouped else {'path': file.name})
                    if file.with_suffix('.moved').exists():
                        file.with_suffix('.moved').rename(file)
                    if grouped:
                        self.assertEqual(data['status'], 'restart_required')
                        data = data['conflicts'][0]
                    self.assertIsNone(data['current_winner'])
                    self.assertIsNone(data['winning_physical_path'])
                    self.assertEqual(data['winner_evidence'], 'unknown')
                    self.assertIn('idle', data['reason'])

    def test_scalar_healthy_keeps_shape_and_same_cost_as_one_group(self):
        file = self.own / 'a.dds'
        org = self.organizer
        org.findFileInfos = Mock(side_effect=lambda d, accept: accept(
            SimpleNamespace(filePath=str(file), origins=['B'], archive='')))
        with patch.object(self.ops, '_conflict_provider', wraps=self.ops._conflict_provider) as provider:
            single = self.inspect('file_conflict', {'path': file.name})
            self.assertEqual(provider.call_count, 2)
            self.assertEqual(org.findFileInfos.call_count, 1)
            group, = self.inspect('file_conflict', {'paths': [file.name]})['conflicts']
            self.assertEqual(provider.call_count, 4)
            self.assertEqual(org.findFileInfos.call_count, 2)
        self.assertEqual(single, group)
        self.assertEqual(single['current_winner'], 'B')
        self.assertEqual(single['winner_evidence'], 'loose')
        self.assertEqual(single['winning_physical_path'], str(file))
