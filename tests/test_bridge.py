from contextlib import contextmanager
import importlib.util
import json
import os
import shutil
import sys
import tempfile
import types
import unittest
from enum import IntFlag, Enum
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
package = types.ModuleType('mo2_codex_bridge')
package.__path__ = [str(ROOT / 'mo2_codex_bridge')]
sys.modules['mo2_codex_bridge'] = package
from mo2_codex_bridge.common import contained_path, safe_name, digest
from mo2_codex_bridge.operations import Operations
from mo2_codex_bridge import profile_usage


class ModState(IntFlag):
    ACTIVE = 1


class PluginState(Enum):
    ACTIVE = 1
    INACTIVE = 0


class LoadOrderMechanism(Enum):
    NONE = 0
    FileTime = FILE_TIME = 1
    PluginsTxt = PLUGINS_TXT = 2


class Version:
    def displayString(self):
        return '1.0'


class Mod:
    def __init__(self, root, name):
        self.root, self._name = root, name
        (root / name).mkdir(exist_ok=True)
    def name(self): return self._name
    def absolutePath(self): return str(self.root / self._name)
    def isForeign(self): return False
    def isOverwrite(self): return False
    def isBackup(self): return False
    def isSeparator(self): return self._name.endswith('_separator')
    def version(self): return Version()
    def newestVersion(self): return Version()
    def nexusId(self): return 0


class ModList:
    def __init__(self, root):
        self.root = root
        self.mods = {n: Mod(root, n) for n in ['A', 'B']}
        self.order = list(self.mods)
        self.active = {'A', 'B'}
        self.profile = root.parent / 'profile'
        self.defer_save = False
        self.write_files()
    def write_files(self):
        (self.profile / 'modlist.txt').write_text('# MO2\n' + '\n'.join(
            ('+' if n in self.active else '-') + n for n in reversed(self.order)) + '\n', encoding='utf-8')
    def allModsByProfilePriority(self): return self.order
    def allMods(self): return self.order + ['Overwrite']
    def getMod(self, name): return self.mods.get(name)
    def displayName(self, name): return name
    def state(self, name): return ModState.ACTIVE if name in self.active else ModState(0)
    def priority(self, name): return self.order.index(name)
    def setPriority(self, name, priority):
        self.order.remove(name)
        self.order.insert(priority, name)
        if not self.defer_save: self.write_files()
        return True
    def setActive(self, name, value):
        self.active.add(name) if value else self.active.discard(name)
        if not self.defer_save: self.write_files()
        return True
    def removeMod(self, mod):
        path = Path(mod.absolutePath())
        if not path.resolve().is_relative_to(self.root.resolve()):
            raise ValueError('Outside test fixture')
        shutil.rmtree(path)
        self.order.remove(mod.name())
        self.mods.pop(mod.name())
        self.active.discard(mod.name())
        if not self.defer_save: self.write_files()
        return True


class Plugins:
    def __init__(self, profile):
        self.profile = profile
        self.order = ['Master.esm', 'Child.esp']
        self.active = set(self.order)
        self.commit_calls = []
        self.defer_save = False
        self.derived = {}
        self.refresh_indexes()
        self.write_files()
    def pluginNames(self): return list(self.order)
    def priority(self, name): return self.order.index(name)
    def loadOrder(self, name): return self.derived.get(name, -1)
    def state(self, name): return PluginState.ACTIVE if name in self.active else PluginState.INACTIVE
    def origin(self, name): return 'A'
    def masters(self, name): return ['Master.esm'] if name == 'Child.esp' else []
    def isLightFlagged(self, name): return False
    def hasLightExtension(self, name): return False
    def isMasterFlagged(self, name): return name.endswith('.esm')
    def hasMasterExtension(self, name): return name.endswith('.esm')
    # Model the actual v2.5.2 API bug: these do not update derived indexes or files.
    def setLoadOrder(self, order): self.order = list(order)
    def setState(self, name, state):
        self.active.add(name) if state == PluginState.ACTIVE else self.active.discard(name)
    def refresh_indexes(self):
        self.derived = {n: i for i, n in enumerate(n for n in self.order if n in self.active)}
    def setPriority(self, name, priority):
        self.commit_calls.append((name, priority))
        self.order.remove(name)
        self.order.insert(priority, name)
        self.refresh_indexes()
        if not self.defer_save:
            self.write_files()
        return True
    def write_files(self):
        (self.profile / 'loadorder.txt').write_text('# MO2\n' + '\n'.join(self.order) + '\n', encoding='utf-8')
        (self.profile / 'plugins.txt').write_text('# MO2\n' + '\n'.join(
            ('*' if n in self.active else '') + n for n in self.order if n != 'Master.esm') + '\n', encoding='mbcs' if os.name == 'nt' else 'cp1252')


class Organizer:
    game_inis = ('skyrim.ini', 'skyrimprefs.ini', 'skyrimcustom.ini')

    def add_profile_inis(self, folder=None):
        folder = folder or Path(self.profilePath())
        (folder / 'settings.ini').write_bytes(b'[General]\r\nLocalSettings=true\r\n')
        for name in self.game_inis:
            (folder / name).write_bytes(b'[General]\r\n')

    def __init__(self, root):
        self.root = root
        for n in ['mods', 'downloads', 'profile', 'overwrite']:
            (root / n).mkdir()
        self.ml, self.pl = ModList(root / 'mods'), Plugins(root / 'profile')
    def managedGame(self):
        return types.SimpleNamespace(gameShortName=lambda: 'SkyrimSE', primaryPlugins=lambda: ['Master.esm'],
                                     loadOrderMechanism=lambda: LoadOrderMechanism.PluginsTxt,
                                     iniFiles=lambda: list(self.game_inis))
    def modList(self): return self.ml
    def pluginList(self): return self.pl
    def modsPath(self): return str(self.root / 'mods')
    def downloadsPath(self): return str(self.root / 'downloads')
    def overwritePath(self): return str(self.root / 'overwrite')
    def profilePath(self): return str(self.root / 'profile')
    def profileName(self): return 'Test'
    def appVersion(self): return types.SimpleNamespace(displayString=lambda *args: '2.5.2')
    def profile(self): return self
    def localSettingsEnabled(self): return True
    def getFileOrigins(self, path): return ['A'] if Path(path).suffix.lower() in {'.esp', '.esm', '.esl'} else ['A', 'B']
    def resolvePath(self, path): return str(self.root / 'mods' / 'B' / path)
    def createMod(self, name):
        mod = Mod(self.root / 'mods', name)
        self.ml.mods[name] = mod
        self.ml.order.append(name)
        if not self.ml.defer_save: self.ml.write_files()
        return mod


def setup_asset_mods(case):
    # A and B have no plugins on disk. Their state must not change who
    # supplies the base game's files in these persistence-only simulations.
    BridgeTests.setUp(case)
    case.organizer.pl.origin = lambda name: 'Data'
    case.organizer.getFileOrigins = lambda name: ['Data']


class BridgeTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.organizer = Organizer(self.root)
        self.ops = Operations(self.organizer, types.SimpleNamespace(ModState=ModState, PluginState=PluginState, GuessedString=str), self.root / 'data', lambda: None, wait_until=lambda check, timeout: check())
        self.ops.m.LoadOrderMechanism = LoadOrderMechanism
        self.ops.removal_policy_guard = lambda: True
        # The offline organizer has no Qt window. Supply an empty lock model
        # for this fixture only. Other windows use the real adapter.
        from mo2_codex_bridge import plugin_order_locks
        window = self.ops.plugin_window = object()
        native = plugin_order_locks._live_locked_names
        self.enterContext(patch.object(plugin_order_locks, '_live_locked_names',
                                       lambda w, names: iter(()) if w is window else native(w, names)))
        fixture_root = self.root

        class FixtureProfileOS:
            def __getattr__(self, attr):
                return getattr(os, attr)

            @staticmethod
            @contextmanager
            def scandir(path):
                with os.scandir(path) as iterator:
                    if Path(path) == fixture_root:
                        # The legacy fixture's profile and storage folders share
                        # a parent. Real profiles each sit under a profiles root.
                        storage = {'mods', 'downloads', 'overwrite', 'data', 'game'}
                        yield (entry for entry in iterator if entry.name not in storage)
                    else:
                        yield iterator

        self.enterContext(patch.object(profile_usage, 'os', FixtureProfileOS()))
    def tearDown(self):
        self.temporary.cleanup()
    def change(self, action, **params):
        snapshot = self.ops.snapshot()
        params.update(expected_profile=snapshot['profile'], expected_revision=snapshot['revision'])
        if action == 'remove_mod' and params.get('acknowledge_shared_folder') is True and 'expected_removal_scope' not in params:
            params['expected_removal_scope'] = profile_usage.capture_removal_scope(self.ops, params['mod'])['revision']
        return self.ops.dispatch(action, params)
    def test_snapshot_reads_current_api_state(self):
        self.assertEqual(self.ops.dispatch('snapshot', {})['profile'], 'Test')
        self.organizer.ml.active.discard('A')
        self.assertFalse(self.ops.snapshot()['mods'][0]['active'])

    def test_compact_snapshot_is_explicit_and_shares_full_write_context(self):
        full = self.ops.dispatch('snapshot', {})
        self.assertEqual(self.ops.dispatch('snapshot', {'compact': False}), full)
        compact = self.ops.dispatch('snapshot', {'compact': True})
        inventory = {'mods', 'plugins'}
        self.assertEqual(compact, {
            **{key: value for key, value in full.items() if key not in inventory},
            'compact': True, 'mod_count': len(full['mods']), 'plugin_count': len(full['plugins']),
        })
        for value in (None, 'true', 1, [], {}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, 'compact must be a boolean'):
                self.ops.dispatch('snapshot', {'compact': value})

    def test_remote_notice_does_not_invalidate_write_but_is_protected_in_recovery_snapshot(self):
        from mo2_codex_bridge.order_recovery import validate_backup_snapshot

        compact = self.ops.dispatch('snapshot', {'compact': True})
        self.organizer.ml.mods['A'].newestVersion = lambda: types.SimpleNamespace(displayString=lambda: '2.0')
        refreshed = self.ops.snapshot()
        self.assertEqual(refreshed['mods'][0]['latest_known_version'], '2.0')
        self.assertEqual(refreshed['revision'], compact['revision'])
        changed = self.ops.dispatch('set_mod_active', {'mod': 'B', 'active': False,
            'expected_profile': compact['profile'], 'expected_revision': compact['revision']})
        before_path = self.ops.data / 'backups' / changed['backup_id'] / 'before.json'
        before = json.loads(before_path.read_bytes())
        validate_backup_snapshot(before)
        original_recovery_digest = digest(json.dumps({key: value for key, value in before.items()
            if key != 'revision'}, sort_keys=True).encode())
        self.assertEqual(before['revision'], original_recovery_digest)
        self.assertNotEqual(before['revision'], compact['revision'])
        self.assertEqual(before['mods'][0]['latest_known_version'], '2.0')
        self.assertFalse(self.ops.is_active('B'))
        before['mods'][0]['latest_known_version'] = 'changed after backup'
        with self.assertRaisesRegex(ValueError, 'integrity check failed'):
            validate_backup_snapshot(before)

    def test_installed_version_invalidates_compact_revision_before_backup(self):
        compact = self.ops.dispatch('snapshot', {'compact': True})
        self.organizer.ml.mods['A'].version = lambda: types.SimpleNamespace(displayString=lambda: '2.0')
        with self.assertRaisesRegex(ValueError, 'state changed') as error:
            self.ops.dispatch('set_mod_active', {'mod': 'B', 'active': False,
                'expected_profile': compact['profile'], 'expected_revision': compact['revision']})
        self.assertFalse(error.exception.bridge_failure['changes_may_have_occurred'])
        self.assertTrue(self.ops.is_active('B'))
        self.assertEqual(list((self.ops.data / 'backups').glob('*')), [])
    def test_traversal_absolute_ads_and_protected_files(self):
        for path in ['../outside.ini', '/outside.ini', 'C:/outside.ini', 'file.ini:payload', 'a/../file.ini', 'meta.ini', 'sub/modlist.txt', 'script.py', 'a\\..\\bad.ini']:
            with self.subTest(path=path), self.assertRaises(ValueError):
                contained_path(self.root, path, text_only=True)
    def test_invalid_windows_names(self):
        for name in ['..', 'NUL', 'CON.ini', 'COM1', 'trailing.', 'a/b', 'a\\b', ' name']:
            with self.subTest(name=name), self.assertRaises(ValueError): safe_name(name)
    def test_stale_snapshot_prevents_mutation(self):
        snapshot = self.ops.snapshot()
        self.organizer.ml.active.discard('A')
        with self.assertRaisesRegex(ValueError, 'state changed'):
            self.ops.dispatch('set_mod_active', {'mod': 'B', 'active': False, 'expected_profile': 'Test', 'expected_revision': snapshot['revision']})
        self.assertIn('B', self.organizer.ml.active)
    def test_running_game_prevents_mutation(self):
        self.ops.running.add('SkyrimSE.exe')
        with self.assertRaisesRegex(ValueError, 'Close the game'): self.change('set_mod_active', mod='A', active=False)
    def test_configuration_backup_restore_and_later_changes(self):
        path = self.root / 'mods/A/options.ini'
        path.write_bytes(b'[Settings]\r\nValue=1\r\n')
        result = self.change('write_config', mod='A', path='options.ini', expected_sha256=digest(path.read_bytes()), text='[Settings]\r\nValue=2\r\n')
        self.assertIn('Value=2', path.read_text())
        self.change('restore_config', backup_id=result['backup_id'])
        self.assertEqual(path.read_bytes(), b'[Settings]\r\nValue=1\r\n')
        with self.assertRaisesRegex(ValueError, 'File changed'): self.change('restore_config', backup_id=result['backup_id'])
    def test_configuration_hash_prevents_overwriting_later_work(self):
        path = self.root / 'mods/A/options.ini'
        path.write_text('new work')
        with self.assertRaisesRegex(ValueError, 'file changed'):
            self.change('write_config', mod='A', path='options.ini', expected_sha256='oldhash', text='replacement')
        self.assertEqual(path.read_text(), 'new work')
    def test_invalid_json_prevents_write(self):
        with self.assertRaises(json.JSONDecodeError):
            self.change('write_config', mod='A', path='options.json', expected_sha256=None, text='{')
        self.assertFalse((self.root / 'mods/A/options.json').exists())
    def test_separator_creation_uses_mo2_api(self):
        result = self.change('create_separator', name='01 Core', priority=0)
        self.assertTrue(result['separator'])
        self.assertEqual(self.organizer.ml.order[0], '01 Core_separator')
        with self.assertRaisesRegex(ValueError, 'already exists'): self.change('create_separator', name='01 Core')
    def test_plugin_dependencies_and_order(self):
        with self.assertRaisesRegex(ValueError, 'dependent'): self.change('set_plugin_active', plugin='Master.esm', active=False)
        with self.assertRaisesRegex(ValueError, 'master must load'): self.change('set_plugin_order', plugins=['Child.esp', 'Master.esm'])
        with self.assertRaisesRegex(ValueError, 'exactly once'): self.change('set_plugin_order', plugins=['Master.esm'])
    def test_hide_and_unhide_preserve_data(self):
        path = self.root / 'mods/A/example.txt'
        path.write_bytes(b'original')
        self.change('hide_file', mod='A', path='example.txt')
        self.assertFalse(path.exists())
        self.change('unhide_file', mod='A', path='example.txt')
        self.assertEqual(path.read_bytes(), b'original')
    def test_restore_order_preserves_file_contents(self):
        result = self.change('set_mod_priority', mod='A', priority=1)
        self.assertEqual(self.organizer.ml.order, ['B', 'A'])
        self.change('restore_order', backup_id=result['backup_id'])
        self.assertEqual(self.organizer.ml.order, ['A', 'B'])
    def test_diagnostics_identifies_disabled_master(self):
        self.organizer.pl.active.remove('Master.esm')
        report = self.ops.dispatch('diagnostics', {})
        self.assertEqual(report['problems'][0]['type'], 'missing_or_disabled_master')
    def test_conflict_scope_uses_vfs(self):
        report = self.ops.dispatch('file_conflict', {'path': 'textures/example.dds'})
        self.assertEqual(report['origins_in_priority_order'], ['A', 'B'])
        # The mock resolves B while the index's first entry is A.
        self.assertIsNone(report['winning_physical_path'])
        self.assertIsNone(report['current_winner'])
        self.assertEqual(report['winner_evidence'], 'unknown')
    def test_removal_requires_acknowledgement_and_saves_only_profile_metadata(self):
        path = self.root / 'mods/B/options.ini'
        path.write_bytes(b'irreplaceable user configuration')
        scope = profile_usage.capture_removal_scope(self.ops, 'B')['revision']
        with self.assertRaisesRegex(ValueError, 'every profile'):
            self.change('remove_mod', mod='B', expected_removal_scope=scope)
        self.assertTrue(path.exists())
        result = self.change('remove_mod', mod='B', acknowledge_shared_folder=True)
        self.assertFalse(path.exists())
        self.assertIs(result['payload_backup_created'], False)
        self.assertIs(result['restoring_mod_files_requires_user_backup'], True)
        backup = self.ops.data / 'backups' / result['backup_id']
        self.assertTrue((backup / 'saved-profile' / 'modlist.txt').is_file())
        self.assertFalse((backup / 'removed-mod').exists())
    def test_separator_removal_refreshes_live_model(self):
        created = self.change('create_separator', name='Empty')
        calls = []
        self.ops.refresh = lambda: calls.append(True)
        self.change('remove_empty_separator', mod=created['name'])
        self.assertTrue(calls)
        self.assertNotIn(created['name'], [x['name'] for x in self.ops.snapshot()['mods']])


if __name__ == '__main__':
    unittest.main(verbosity=2)
