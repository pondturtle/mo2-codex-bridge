"""Passive Skyrim SE profile reads, local writes and recovery on disposable files."""
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

import test_bridge
import test_04rc4_panel as panel
from mo2_codex_bridge import config_recovery, configuration_encoding as encoding
from mo2_codex_bridge.common import digest


class ProfileConfiguration(unittest.TestCase):
    tearDown = test_bridge.BridgeTests.tearDown
    change = test_bridge.BridgeTests.change

    def setUp(self):
        test_bridge.BridgeTests.setUp(self)
        self.folder = self.root / 'profile'
        self.settings = self.folder / 'settings.ini'
        self.target = self.folder / 'skyrim.ini'
        self.sibling = self.folder / 'skyrimcustom.ini'
        self.organizer.add_profile_inis()
        self.game = self.organizer.managedGame()
        self.organizer.managedGame = lambda: self.game
        self.params = {'scope': 'profile', 'path': self.target.name}
        self.events = []

        # Model MO2 2.5.2 Profile::localSettingsEnabled and the path API
        # that calls it. Even an attempted repair must fail these tests.
        def repair(*args):
            self.events.append('getter')
            missing = [self.folder / name for name in self.organizer.game_inis
                       if not (self.folder / name).exists()]
            if missing:
                self.events.append('initialize')
                for path in missing:
                    self.events.append('copy')
                    path.write_bytes(b'copied by native getter')
                self.events.append('modal')
            return True

        self.organizer.localSettingsEnabled = self.organizer.absoluteIniFilePath = repair
        self.ops.refresh = Mock(side_effect=repair)
        self.addCleanup(self.assertEqual, self.events, [])

    def read(self, **params):
        return self.ops.dispatch('read_config', {**self.params, **params})

    def write(self, text='replacement'):
        expected = digest(self.target.read_bytes()) if self.target.exists() else None
        return self.change('write_config', **self.params, text=text, expected_sha256=expected)

    def restore(self, result):
        return self.change('restore_config', backup_id=result['backup_id'])

    def files(self):
        return {p.name: p.read_bytes() for p in self.folder.iterdir()}

    def test_read_queue_with_changes_disabled_never_creates_ini_or_calls_native_getters(self):
        fixture = panel.PanelTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.settings['allow_changes'] = False
        fixture.start(fixture.window)
        fixture.owner.ops.dispatch = self.ops.dispatch

        def queued(**params):
            before = self.files()
            receipt = fixture.owner.enqueue({'action': 'read_config', 'params': {**self.params, **params}})
            fixture.owner.tick()
            result = fixture.owner.get_job(receipt['job_id'])
            self.assertEqual(self.files(), before)
            self.assertFalse(self.ops.data.exists())
            return result

        with patch.object(fixture.plugin.QApplication,
                          'activeModalWidget', return_value=object()):
            self.assertIn('Close the current MO2 dialog', queued()['error'])
        self.assertEqual(queued()['status'], 'done')
        self.sibling.unlink()
        self.assertIn('Missing profile game INI', queued()['error'])
        self.assertIn('start_line', queued(start_line=0)['error'])
        self.assertFalse(queued(path=self.sibling.name)['result']['exists'])
        self.settings.unlink()
        self.assertIn('LocalSettings', queued(path=self.sibling.name)['error'])

    def test_bad_windows_hash_and_names_rejected_before_game_lookup(self):
        with patch.object(self.organizer, 'managedGame', side_effect=AssertionError('premature API call')):
            for params in ({'line_count': 201}, {'start_line': False}, {'expected_sha256': None},
                           {'path': 'Other.ini'}, {'path': 'settings.ini'}, {'path': None},
                           {'path': r'Sub\Skyrim.ini'}, {'path': r'C:\Skyrim.ini'}, {'path': 'SKyrim.ini'}):
                with self.subTest(params=params), self.assertRaises(ValueError):
                    self.read(**params)

    def test_unique_explicit_saved_local_flag_required(self):
        for invalid in (b'', b'[General]\nLocalSettings=false', b'LocalSettings=true',
                        b'[General]\nLocalSettings=@Invalid()', b'[General]\nLocalSettings=1',
                        b'[General]\nLocalSettings=true\nLOCALSETTINGS=false',
                        b'[General]\nLocalSettings=true\nLocalSettings=true',
                        b'[General]\nLocalSettings=true\n[general]\nLocalSettings=true',
                        b'[General]\nLocalSettings=true\n[ General ]\nLocalSettings=false',
                        b'[General]\nOther="abc\nLocalSettings=true',
                        b'[General]\n\xc2\xa0LocalSettings=true',
                        b'[General]\nLocalSettings=true\nLocal%53ettings=false',
                        b'[General]\nOther=\\\nLocalSettings=true', b'[General]\nLocalSettings=true\x00',
                        b'[General]\nLocalSaves=true\n[Settings]\nLocalSettings=true', b'\xff',
                        b'[General]\nLocalSettings=true\n;' + b'x' * (1024 * 1024)):
            self.settings.write_bytes(invalid)
            with self.subTest(value=invalid[:64]), self.assertRaisesRegex(ValueError, 'LocalSettings'):
                self.read()
            self.assertEqual(self.settings.read_bytes(), invalid)
        with self.assertRaisesRegex(ValueError, 'LocalSettings'):
            self.write()
        self.settings.write_bytes(b'\xef\xbb\xbf[General]\r\nLocalSettings=true\r\nLocalSaves=false\r\n'
                                  b'[forced_libraries]\r\n1\\enabled=true\r\n')
        self.assertTrue(self.read()['exists'])

    def test_non_profile_configurations_do_not_require_profile_settings_or_ini_support(self):
        self.game.gameShortName = lambda: 'Other'
        self.game.iniFiles = Mock(side_effect=AssertionError('game INIs queried'))
        self.ops.refresh = Mock()
        self.settings.unlink()
        self.sibling.unlink()
        for params in ({'scope': 'mod', 'mod': 'A'}, {'scope': 'overwrite'}):
            params['path'] = 'ordinary.cfg'
            self.assertFalse(self.ops.dispatch('read_config', params)['exists'])
            # Creating a file triggers a native refresh, even outside the profile.
            with self.assertRaisesRegex(ValueError, 'Skyrim SE only'):
                self.change('write_config', **params, text='new', expected_sha256=None)
            self.game.gameShortName = lambda: 'SkyrimSE'
            written = self.change('write_config', **params, text='new', expected_sha256=None)
            self.assertFalse(self.restore(written)['exists'])
            self.game.gameShortName = lambda: 'Other'

    def test_declared_windows_paths_supply_only_the_local_leaf(self):
        external = self.root / 'documents'
        external.mkdir()
        global_ini = external / self.target.name
        global_ini.write_bytes(b'global')
        self.game.iniFiles = lambda: [str(global_ini).replace('/', '\\'),
                                      r'My Games\Skyrim SE\SkyrimPrefs.ini', 'skyrimcustom.ini']
        self.game.documentsDirectory = Mock(side_effect=AssertionError('global path requested'))
        self.assertEqual(self.read(path='Skyrim.ini')['text'], '[General]\r\n')
        written = self.write()
        self.assertEqual(Path(written['path']), self.target)
        self.assertEqual(self.target.read_bytes(), b'replacement')
        self.restore(written)
        self.assertEqual(global_ini.read_bytes(), b'global')

    def test_missing_ambiguous_or_unexpected_declarations_never_authorize(self):
        names = list(self.organizer.game_inis)
        before = self.files()
        for invalid in ([], None, 'skyrim.ini', names[:-1], [*names, 'SKYRIM.INI'],
                        [None, *names[1:]], ['other.ini', *names[1:]], ['SkyrimPrefs.ini', *names[1:]],
                        [r'..\Skyrim.ini', *names[1:]], [r'\\server\share\Skyrim.ini', *names[1:]],
                        [r'C:Skyrim.ini', *names[1:]], ['file:Skyrim.ini', *names[1:]]):
            self.game.iniFiles = lambda: invalid
            with self.subTest(names=invalid):
                with self.assertRaises(ValueError):
                    self.read()
                with self.assertRaises(ValueError):
                    self.write()
        self.assertEqual(self.files(), before)
        del self.game.iniFiles
        with self.assertRaisesRegex(ValueError, 'declarations'):
            self.read()

    def test_unsupported_game_cannot_read_write_or_restore_even_with_matching_names(self):
        written = self.write()
        before = self.files()
        self.game.iniFiles = Mock(side_effect=AssertionError('unsupported game declarations queried'))
        for game in ('Other', 'Skyrim', '', 'SKyrimSE', None):
            self.game.gameShortName = lambda: game
            for call in (self.read, self.write, lambda: self.restore(written)):
                with self.subTest(game=game, call=call), self.assertRaisesRegex(ValueError, 'Skyrim SE only'):
                    call()
        self.assertEqual(self.files(), before)

    def test_sibling_disappearing_during_full_read_is_not_recreated(self):
        decode = encoding.decode_configuration

        def remove(data):
            self.sibling.unlink()
            return decode(data)

        with patch.object(encoding, 'decode_configuration', side_effect=remove):
            with self.assertRaisesRegex(ValueError, 'Missing profile game INI'):
                self.read()
        self.assertFalse(self.sibling.exists())
        with self.assertRaisesRegex(ValueError, 'Missing profile game INI'):
            self.write()

    def test_target_and_sibling_must_be_single_regular_files(self):
        real = encoding._safe_stat
        for path in (self.target, self.sibling):
            def sample(candidate):
                return SimpleNamespace(st_nlink=2) if candidate == path else real(candidate)

            with patch.object(encoding, '_safe_stat', side_effect=sample):
                with self.assertRaisesRegex(ValueError, 'Linked'):
                    self.read()
                with self.assertRaisesRegex(ValueError, 'Linked'):
                    self.write()

    def test_explicit_target_absence_and_exact_inverse_restore_without_refresh(self):
        self.target.unlink()
        self.assertFalse(self.read(line_count=1)['exists'])
        with self.assertRaisesRegex(ValueError, 'expected_sha256'):
            self.change('write_config', **self.params, text='new')
        written = self.write()
        self.assertTrue(written['recovery_verified'])
        restored = self.restore(written)
        self.assertFalse(restored['exists'])
        self.assertFalse(self.target.exists())
        folder = self.ops.data / 'backups' / restored['backup_id']
        self.assertEqual((folder / 'config-before.bin').read_bytes(), b'replacement')
        self.assertFalse(json.loads((folder / 'config.json').read_bytes())['after_exists'])
        self.assertTrue(self.restore(restored)['exists'])
        self.assertEqual(self.target.read_bytes(), b'replacement')
        self.ops.refresh.assert_not_called()

    def test_local_settings_change_at_final_policy_call_stops_replacement(self):
        old = self.target.read_bytes()

        def disable_if_staged():
            if list(self.folder.glob('.bridge-*')):
                self.settings.write_bytes(b'[General]\nLocalSettings=false')

        self.ops.write_policy_guard = disable_if_staged
        with self.assertRaisesRegex(ValueError, 'LocalSettings'):
            self.write()
        self.assertEqual(self.target.read_bytes(), old)
        self.assertEqual(list(self.folder.glob('.bridge-*')), [])

    def test_new_target_before_restore_unlink_is_preserved(self):
        self.target.unlink()
        written = self.write()
        self.ops.write_policy_guard = lambda: self.target.write_bytes(b'newer work')
        with self.assertRaisesRegex(ValueError, 'newer work was preserved'):
            self.restore(written)
        self.assertEqual(self.target.read_bytes(), b'newer work')

    def test_restore_refuses_declaration_change_during_staging(self):
        written = self.write()
        real = config_recovery.atomic_write

        def stage(path, data, *, before_replace):
            def change_game():
                self.game.iniFiles = lambda: []
                before_replace()
            real(path, data, before_replace=change_game)

        with patch.object(config_recovery, 'atomic_write', side_effect=stage):
            with self.assertRaisesRegex(ValueError, 'declarations'):
                self.restore(written)
        self.assertEqual(self.target.read_bytes(), b'replacement')

    def test_changed_profile_after_replacement_reports_partial_and_keeps_recovery(self):
        real = config_recovery.atomic_write
        original = self.target.read_bytes()

        def change_profile(*args, **kwargs):
            real(*args, **kwargs)
            self.organizer.profileName = lambda: 'Other profile'

        with patch.object(config_recovery, 'atomic_write', side_effect=change_profile):
            with self.assertRaisesRegex(ValueError, 'identity changed') as caught:
                self.write()
        receipt = caught.exception.recovery_details
        self.assertEqual(receipt['stage'], 'verify-final-state')
        self.assertTrue(receipt['changes_may_have_occurred'])
        self.assertIn('observation_error', receipt)
        self.assertEqual(self.target.read_bytes(), b'replacement')
        self.assertEqual((Path(receipt['recovery_backup_path']) / 'config-before.bin').read_bytes(), original)

    def test_only_skyrim_se_applies_plugin_slot_budgets(self):
        rows = [dict(name=f'{i}.esp', active=True, light=i >= 255, masters=[], priority=i)
                for i in range(255 + 4097)]
        rows[0]['masters'] = ['unavailable.esm']
        with patch.object(self.ops, '_plugin_rows', return_value=rows):
            result = self.ops.dispatch('diagnostics', {})
            self.assertEqual([problem['type'] for problem in result['problems']],
                             ['missing_or_disabled_master', 'full_plugin_limit', 'light_plugin_limit'])
            for game in ('Other', None, 'SKyrimSE'):
                self.game.gameShortName = lambda: game
                result = self.ops.dispatch('diagnostics', {})
                self.assertEqual([p['type'] for p in result['problems']], ['missing_or_disabled_master'])
                self.assertEqual((result['full_plugins'], result['light_plugins']), (255, 4097))
                self.assertFalse(result['plugin_limits_checked'])
