"""Offline Skyrim declarations and list-format controls. No native list reader."""
from enum import Enum
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_051_le
from test_bridge import LoadOrderMechanism as Mode
from mo2_codex_bridge import game_capabilities as caps, profile_state_diff, profile_usage
from mo2_codex_bridge.configuration_encoding import declared_inis
from mo2_codex_bridge.persistence import PluginPersistence, plugin_file_lines
from mo2_codex_bridge.planned_profile_state import check_saved_plugins


class GameDeclarations(unittest.TestCase):
    setUp = test_051_le.SkyrimModes.setUp
    tearDown = test_051_le.SkyrimModes.tearDown
    select = test_051_le.SkyrimModes.select
    saved = test_051_le.SkyrimModes.saved

    def details(self):
        return self.ops.dispatch('status', {'include_game_details': True})['game_details']

    def test_idle_status_and_help_skip_optional_features(self):
        self.organizer.gameFeatures = Mock(side_effect=AssertionError)
        for le in (False, True):
            self.select(le=le)
            self.assertNotIn('game_details', self.ops.dispatch('status', {}))
            help_row = self.ops.dispatch('action_help', {'action': 'set_plugin_active'})
            self.assertIn('PluginsTxt', help_row['support'])
            self.assertIn('Allow changes', help_row['approval'])
            self.assertIn('blockers', help_row['support'])
            nexus = self.ops.dispatch('action_help', {'action': 'nexus_download'})
            self.assertNotIn('PluginsTxt', nexus['support'])
            self.assertEqual(self.game.loadOrderMechanism.call_count, int(not le))
            for getter in (self.game.iniFiles, self.game.binaryName, self.ops.running.script_extender,
                           self.organizer.gameFeatures):
                getter.assert_not_called()

    def test_only_real_booleans_from_game_plugins_and_no_mutating_readers(self):
        self.select()
        self.ops.m.GamePlugins = object()
        feature = SimpleNamespace(lightPluginsAreSupported=Mock(return_value=False),
                                  mediumPluginsAreSupported=Mock(return_value=True),
                                  readPluginLists=Mock(), getLoadOrder=Mock(), writePluginLists=Mock())
        query = Mock(return_value=feature)
        self.organizer.gameFeatures = lambda: SimpleNamespace(gameFeature=query)
        details = self.details()
        query.assert_called_once_with(self.ops.m.GamePlugins)
        self.assertIs(details['light_plugins'], False)
        self.assertIs(details['medium_plugins'], True)
        feature.lightPluginsAreSupported.side_effect = RuntimeError('private')
        feature.mediumPluginsAreSupported.return_value = 1
        details = self.details()
        self.assertNotIn('private', repr(details))
        self.assertIsNone(details['light_plugins'])
        self.assertIsNone(details['medium_plugins'])
        for getter in (feature.readPluginLists, feature.getLoadOrder, feature.writePluginLists,
                       self.organizer.localSettingsEnabled):
            getter.assert_not_called()
        self.assertEqual(self.saved(), self.initial)

    def test_classic_declarations_never_grant_ini_or_list_authority(self):
        self.select()
        for mode, expected in ((Mode.PLUGINS_TXT, 'PluginsTxt'), (Mode.FILE_TIME, 'FileTime'),
                               (Mode.NONE, 'None'), (None, None)):
            self.game.loadOrderMechanism.return_value = mode
            self.assertEqual(self.details()['load_order_mechanism'], expected)
            with self.assertRaises(ValueError):
                caps.require_write_context(self.organizer, self.ops.m)
            with self.assertRaises(ValueError):
                declared_inis(self.game)
        self.game.binaryName.return_value = r'C:\private\TESV.exe'
        self.ops.running.script_extender.return_value.loaderName = lambda: 'token.exe'
        self.game.iniFiles.return_value = ['skyrim.ini', 'SKYRIM.ini']
        details = self.details()
        for key in ('binary', 'loader', 'profile_inis'):
            self.assertIsNone(details[key])
        self.assertNotIn('private', repr(details))
        self.assertEqual(self.saved(), self.initial)

    def test_identity_excludes_aliases_unicode_lookalikes_and_subclasses(self):
        self.select(le=False)
        self.game.validShortNames = Mock(return_value=['SkyrimSE'])
        self.game.gameNexusName = Mock(return_value='skyrimspecialedition')
        for value in ('Skyrim', 'SKyrimSE', 'SkyrimSE ', 'skyrimspecialedition', None,
                      type('Alias', (str,), {})('SkyrimSE')):
            self.game.gameShortName = lambda: value
            with self.assertRaises(ValueError):
                caps.require_write_context(self.organizer, self.ops.m)
        self.game.validShortNames.assert_not_called()
        self.game.gameNexusName.assert_not_called()
        self.game.loadOrderMechanism.assert_not_called()

    def test_se_non_native_or_unverified_mode_cannot_use_list_proof(self):
        self.select(le=False)
        foreign = Enum('LoadOrderMechanism', ['PluginsTxt'])
        for values in ({'PluginsTxt': 1, 'FileTime': 1}, {'PluginsTxt': 1, 'PLUGINS_TXT': 2}):
            conflict = Enum('LoadOrderMechanism', values)
            self.game.loadOrderMechanism.return_value = conflict.PluginsTxt
            self.assertIsNone(caps.load_order_mechanism(self.game, SimpleNamespace(LoadOrderMechanism=conflict)))
        for value in ('PluginsTxt', 2, True, None, SimpleNamespace(name='PluginsTxt'),
                      Mode.FileTime, Mode.NONE, foreign.PluginsTxt):
            with self.subTest(value=value):
                self.game.loadOrderMechanism.return_value = value
                with self.assertRaises(ValueError):
                    caps.require_write_context(self.organizer, self.ops.m)
                self.assertEqual(self.ops.dispatch('profile_state_diff', {})['status'], 'inconclusive')
                with self.assertRaises(RuntimeError):
                    PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until, verify_only=True)
        self.assertEqual(self.saved(), self.initial)

    def test_mode_drift_invalidates_matching_rows(self):
        self.select(le=False)
        read = profile_state_diff._saved_observations

        def change_mode(folder):
            self.game.loadOrderMechanism.return_value = Mode.FileTime
            return read(folder)

        with patch.object(profile_state_diff, '_saved_observations', change_mode):
            diff = self.ops.dispatch('profile_state_diff', {})
        self.assertEqual(diff['status'], 'inconclusive')
        self.assertFalse(diff['files'])
        with self.assertRaises(ValueError):
            check_saved_plugins(self.organizer, self.initial, self.ops.snapshot()['plugins'])
        self.assertEqual(self.saved(), self.initial)

    def test_se_and_classic_plugins_txt_are_distinct_even_with_same_live_rows(self):
        # Compare *fixtures* only. The classic writer includes active primaries
        # and skips inactive names. No runtime LE verifier or change path.
        self.select(le=False)
        se = self.initial
        live = self.ops.snapshot()['plugins']
        self.assertFalse(check_saved_plugins(self.organizer, se, live))
        self.select()
        classic = self.initial
        self.assertEqual(se['loadorder.txt'], classic['loadorder.txt'])
        self.assertEqual([row['name'] for row in live if row['active']],
                         plugin_file_lines(classic['plugins.txt'], 'plugins.txt'))
        self.assertEqual([row['name'] for row in live], plugin_file_lines(classic['loadorder.txt'], 'loadorder.txt'))
        self.assertEqual(plugin_file_lines(se['plugins.txt'], 'plugins.txt'), ['*Enabled.esp', 'Optional.esp'])
        with patch.object(profile_usage, '_SYSTEM_ENCODING', 'cp1250'):
            for file, encoding in (('plugins.txt', 'cp1250'), ('loadorder.txt', 'utf-8')):
                data = classic[file].replace(b'Enabled', 'Café'.encode(encoding))
                self.assertIn('Café.esp', plugin_file_lines(data, file))
        self.select(le=False)
        with self.assertRaises(ValueError):
            check_saved_plugins(self.organizer, classic, live)
