"""Passive Skyrim compatibility boundaries. No game, downloads or native plugin required."""
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_bridge
from test_skse_exit import FakeObserver
from mo2_codex_bridge import profile_state_diff
from mo2_codex_bridge.configuration_encoding import declared_inis
from mo2_codex_bridge.nexus_links import parse_nexus_link
from mo2_codex_bridge.persistence import PluginPersistence
from mo2_codex_bridge.planned_profile_state import check_saved_plugins
from mo2_codex_bridge.running_apps import RunningApplications


class SkyrimModes(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.ops.running = RunningApplications(observer=FakeObserver())
        self.ops.running.managed_game = lambda: self.game
        self.pl = self.organizer.pl
        self.pl.order = ['Skyrim.esm', 'Update.esm', 'Enabled.esp', 'Optional.esp']
        self.pl.active = set(self.pl.order[:-1])
        self.pl.refresh_indexes()
        self.pl.masters = lambda name: ['Skyrim.esm'] if name.endswith('.esp') else []
        self.profile = self.root / 'profile'
        for owner, names in ((self.pl, ('setPriority', 'setLoadOrder', 'setState')),
                             (self.organizer.ml, ('setActive', 'setPriority')),
                             (self.organizer, ('localSettingsEnabled',))):
            for name in names:
                self.enterContext(patch.object(owner, name, side_effect=AssertionError(name)))

    def select(self, *, le=True, mode='PluginsTxt'):
        # Model only the shared primaries present in this small fixture.
        self.game = SimpleNamespace(
            gameShortName=lambda: 'Skyrim' if le else 'SkyrimSE',
            gameNexusName=lambda: 'skyrim' if le else 'skyrimspecialedition',
            validShortNames=lambda: ['Skyrim', 'SkyrimSE'],
            binaryName=Mock(return_value='TESV.exe' if le else 'SkyrimSE.exe'),
            primaryPlugins=lambda: self.pl.order[:2],
            iniFiles=Mock(return_value=['skyrim.ini', 'skyrimprefs.ini'] + ([] if le else ['skyrimcustom.ini'])),
            loadOrderMechanism=Mock(return_value=getattr(test_bridge.LoadOrderMechanism, mode) if mode else None),
            getLoadOrder=Mock(side_effect=AssertionError('native read may mutate state')))
        self.organizer.managedGame = lambda: self.game
        extender = SimpleNamespace(loaderName=lambda: 'skse_loader.exe' if le else 'skse64_loader.exe')
        self.ops.running.script_extender = Mock(return_value=extender)
        # LE uses unstarred active names, SE records inactive rows too.
        (self.profile / 'plugins.txt').write_bytes(
            b'Skyrim.esm\r\nUpdate.esm\r\nEnabled.esp\r\n' if le else b'*Enabled.esp\r\nOptional.esp\r\n')
        (self.profile / 'loadorder.txt').write_bytes(('\r\n'.join(self.pl.order) + '\r\n').encode())
        self.initial = self.saved()

    def saved(self):
        return {p.name: p.read_bytes() for p in self.profile.iterdir() if p.is_file()}

    def test_le_status_and_focused_reads_have_no_inferred_se_declarations(self):
        self.select()
        details = self.ops.dispatch('status', {'include_game_details': True})['game_details']
        self.assertEqual(details['game'], 'Skyrim')
        self.assertEqual((details['binary'], details['loader']), ('TESV.exe', 'skse_loader.exe'))
        self.assertEqual(details['profile_inis'], ['skyrim.ini', 'skyrimprefs.ini'])
        self.assertEqual(details['load_order_mechanism'], 'PluginsTxt')
        exact = self.ops.dispatch('inventory', {'kind': 'mods', 'exact': 'B'})
        self.assertEqual([row['name'] for row in exact['items']], ['B'])
        self.assertNotIn('revision', exact)
        self.assertIsNone(self.ops.running._skse_paths('skse_loader.exe'))
        self.assertIsNone(self.ops.running._skse_paths('skse64_loader.exe'))
        with self.assertRaisesRegex(ValueError, 'Skyrim SE only'):
            declared_inis(self.game)
        for getter in (self.game.iniFiles, self.game.binaryName, self.ops.running.script_extender):
            getter.assert_called_once_with()
        self.assertEqual(self.saved(), self.initial)

    def test_no_le_saved_proof_even_for_plugins_txt_or_missing_order_file(self):
        for mode in ('PluginsTxt', 'FileTime', None):
            with self.subTest(mode=mode):
                self.select(mode=mode)
                if mode == 'FileTime':
                    (self.profile / 'loadorder.txt').unlink()
                    self.initial = self.saved()
                before = self.ops.dispatch('snapshot', {})
                self.assertEqual(before['recovery_identity']['game'], 'Skyrim')
                with patch.object(profile_state_diff, '_saved_observations', side_effect=AssertionError):
                    diff = self.ops.dispatch('profile_state_diff', {})
                self.assertEqual(diff['status'], 'inconclusive')
                self.assertIn('Special Edition only', diff['reason'])
                self.assertFalse(diff['files'])
                with self.assertRaisesRegex(ValueError, 'Skyrim SE'):
                    check_saved_plugins(self.organizer, self.initial, before['plugins'])
                with self.assertRaisesRegex(RuntimeError, 'Skyrim SE only'):
                    PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until, verify_only=True)
                self.game.getLoadOrder.assert_not_called()
                self.game.loadOrderMechanism.assert_not_called()
                self.assertEqual(self.saved(), self.initial)

    def test_se_control_keeps_declared_names_and_asterisk_membership(self):
        self.select(le=False)
        details = self.ops.dispatch('status', {'include_game_details': True})['game_details']
        self.assertEqual((details['binary'], details['loader']), ('SkyrimSE.exe', 'skse64_loader.exe'))
        self.assertEqual(details['profile_inis'], ['skyrim.ini', 'skyrimprefs.ini', 'skyrimcustom.ini'])
        before = self.ops.dispatch('snapshot', {})
        self.assertEqual(before['recovery_identity']['game'], 'SkyrimSE')
        self.assertEqual(self.ops.dispatch('profile_state_diff', {})['status'], 'match')
        self.assertFalse(check_saved_plugins(self.organizer, self.initial, before['plugins']))
        PluginPersistence(self.organizer, self.ops.m, self.ops.wait_until, verify_only=True)
        with self.assertRaises(ValueError):
            check_saved_plugins(self.organizer, {**self.initial, 'plugins.txt': b'Enabled.esp\n'}, before['plugins'])
        self.assertEqual(self.saved(), self.initial)

    def test_same_nexus_ids_and_aliases_do_not_merge_games(self):
        def link(game):
            return f'https://www.nexusmods.com/{game}/mods/112?tab=files&file_id=123'

        for le, slug, other in ((True, 'skyrim', 'skyrimspecialedition'), (False, 'skyrimspecialedition', 'skyrim')):
            self.select(le=le)
            parsed = parse_nexus_link(link(slug), self.game)
            self.assertEqual((parsed.game, parsed.mod_id, parsed.file_id), (slug, 112, 123))
            with self.assertRaisesRegex(ValueError, 'different game'):
                parse_nexus_link(link(other), self.game)
            self.assertEqual(self.saved(), self.initial)
