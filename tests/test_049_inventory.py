"""Disposable inventory controls for optional metadata and streaming comparison."""
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import weakref

import test_bridge
import test_native_backups as backup
import test_rc3_agent_reads
from mo2_codex_bridge import native_backups


def wire(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'), sort_keys=True).encode()


class Inventory(unittest.TestCase):
    setUp = test_bridge.BridgeTests.setUp
    tearDown = test_bridge.BridgeTests.tearDown
    inspect = test_rc3_agent_reads.AgentReadTests.inspect

    def lookup(self, kind='mods', **kwargs):
        return self.inspect('inventory', {'kind': kind, 'native_details': True, **kwargs})

    def test_exact_native_details_only_before_any_organizer_call(self):
        self.ops.o = None
        for extra in [dict(search='A'), {}, dict(query='A'), dict(kind='overwrite'),
                      dict(names=['A', 'a']), dict(names=['A'], exact='A'),
                      *(dict(native_details=v, exact='A') for v in (1, 0, None, 'true', [], {}))]:
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                self.ops.dispatch('inventory', {'kind': 'mods', 'native_details': True, **extra})

    def test_mod_group_reads_requested_fields_once_without_snapshot_or_extra_model_lookup(self):
        mod = self.organizer.ml.mods['A']
        mod.repository = Mock(return_value='Nexus')
        mod.installationFile = Mock(return_value=r'C:\private\downloads\Mód (Original) [1.0].7z')
        mod.gameName = Mock(return_value='SkyrimSE')
        mod.newestVersion = Mock(return_value=SimpleNamespace(displayString=lambda: '2.1.0'))
        mod.version = Mock(wraps=mod.version)
        getters = (mod.repository, mod.gameName, mod.newestVersion, mod.installationFile)
        with (patch.object(self.ops, 'snapshot', side_effect=AssertionError),
              patch.object(self.organizer, 'modList', wraps=self.organizer.modList) as model):
            ordinary = self.lookup(exact='A', native_details=False)['items'][0]
            self.assertNotIn('latest_known_version', ordinary)
            for getter in getters:
                getter.assert_not_called()
            model.assert_called_once_with()
            model.reset_mock()
            result = self.lookup(names=['B', 'Missing', 'A'])
            model.assert_called_once_with()
            self.assertEqual(mod.version.call_count, 2)
            for getter in getters:
                getter.assert_called_once_with()
        self.assertNotIn('revision', result)
        self.assertEqual(result['missing'], ['Missing'])
        self.assertEqual(result['items'][1], dict(ordinary, game_name='SkyrimSE', repository='Nexus',
                         installation_archive='Mód (Original) [1.0].7z', latest_known_version='2.1.0'))
        self.assertEqual(result['items'][1], self.lookup(exact='A')['items'][0])
        self.assertIsNone(result['items'][0]['repository'])
        self.assertNotIn(b'private', wire(result))
        compact = self.lookup(exact='A', compact=True)['items'][0]
        self.assertEqual(compact, {k: v for k, v in result['items'][1].items() if k not in ('path', 'display_name')})

    def test_absent_invalid_and_failed_getters_expose_no_metadata_or_exception_text(self):
        mod = self.organizer.ml.mods['A']
        mod.gameName = Mock(side_effect=RuntimeError('sensitive exception'))
        mod.version = None
        mod.newestVersion = lambda: SimpleNamespace(isValid=lambda: False, displayString=lambda: '1.0')
        mod.repository = lambda: 'https://private.invalid'
        for raw in ('https://private.invalid/secret.zip', 'nxm://game/mods/12/archive.7z',
                    '//host/private.zip', 'archive.zip?signature=value', 'auth%3Dabc.zip',
                    'token-123.7z', 'auth-key.zip', 'key_abc.rar', 'C:/file.zip:stream.rar', 'file.zip\n', 'CON.zip',
                    '\ud800.zip', 'a' * 252 + '.zip', 17, None):
            mod.installationFile = lambda: raw
            result = self.lookup(exact='A', compact=True)
            self.assertNotIn(b'sensitive', wire(result))
            for key in ('repository', 'installation_archive', 'version', 'latest_known_version', 'game_name'):
                self.assertIsNone(result['items'][0][key])

    def test_flag_and_extension_are_independent_native_hints_including_group_and_unknown_activation(self):
        pl = self.organizer.pl
        pl.state = lambda n: None
        pl.isMasterFlagged = Mock(return_value=True)
        pl.hasMasterExtension = Mock(return_value=False)
        pl.isLightFlagged = Mock(return_value=False)
        pl.hasLightExtension = Mock(return_value=True)
        pl.hasNoRecords = Mock(return_value=True)
        ordinary = self.lookup('plugins', exact='Child.esp', native_details=False)['items'][0]
        pl.hasNoRecords.assert_not_called()
        pl.hasMasterExtension.assert_not_called()
        self.assertNotIn('master_flagged', ordinary)
        pl.isMasterFlagged.reset_mock()
        answer = self.lookup('plugins', names=['Child.esp', 'Gone.esp'])
        pl.isMasterFlagged.assert_called_once_with('Child.esp')
        pl.hasMasterExtension.assert_called_once_with('Child.esp')
        pl.hasNoRecords.assert_called_once_with('Child.esp')
        self.assertNotIn('revision', answer)
        self.assertIn('parse failure', answer['scope'])
        self.assertEqual(answer['missing'], ['Gone.esp'])
        self.assertEqual(answer['unknown_activation_count'], 1)
        self.assertTrue(answer['incomplete'])
        self.assertEqual(answer['items'][0], dict(ordinary, master_flagged=True, master_extension=False,
                         light_flagged=False, light_extension=True, has_no_records=True))
        self.assertEqual(answer['items'][0], self.lookup('plugins', exact='Child.esp')['items'][0])

    def test_missing_failed_nonboolean_plugin_hints_preserve_only_known_combined_values(self):
        pl = self.organizer.pl
        pl.isLightFlagged = None
        pl.hasLightExtension = lambda n: True
        pl.hasMasterExtension = Mock(side_effect=RuntimeError('private'))
        pl.hasNoRecords = lambda n: 0
        row = self.lookup('plugins', exact='Child.esp', compact=True)['items'][0]
        self.assertEqual(row['master_count'], 1)
        self.assertNotIn('masters', row)
        self.assertIs(row['light'], True)
        self.assertIs(row['master_flagged'], False)
        for key in ('master', 'master_extension', 'light_flagged', 'has_no_records'):
            self.assertIsNone(row[key])

    def test_optional_details_keep_profile_and_name_rechecks(self):
        pl = self.organizer.pl
        with patch.object(pl, 'pluginNames', side_effect=[pl.order, []]), self.assertRaises(ValueError):
            self.ops.dispatch('inventory', dict(kind='plugins', exact='Child.esp', native_details=True))
        with patch.object(self.organizer, 'profileName', side_effect=['Test', 'Other']), self.assertRaises(ValueError):
            self.ops.dispatch('inventory', dict(kind='mods', names=['B', 'A'], native_details=True))

    def test_tiny_focused_compact_cost_includes_request_and_keeps_master_counts_and_warnings(self):
        self.organizer.pl.state = lambda n: None
        for fields in (dict(exact='Master.esm'), dict(names=['Child.esp']), dict(search='Master'),
                       dict(exact='Missing.esp'), dict(names=['Master.esm', 'Child.esp'])):
            with self.subTest(fields=fields):
                params = dict(kind='plugins', **fields)
                short = dict(params, compact=True)
                full = self.inspect('inventory', params)
                compact = self.inspect('inventory', short)
                self.assertLess(len(wire(short)) + len(wire(compact)), len(wire(params)) + len(wire(full)))
                self.assertTrue(compact.pop('compact'))
                self.assertIn('Snapshot', compact.pop('scope'))
                full.pop('scope')
                for row in full['items']:
                    row['master_count'] = len(row.pop('masters'))
                self.assertEqual(compact, full)


class BackupComparison(unittest.TestCase):
    def test_permutation_keeps_sorted_revision_and_two_complete_observations(self):
        mods = [backup.FakeMod('a_backup', backup=True), backup.FakeMod('A'), backup.FakeMod('a')]
        o = backup.FakeOrganizer(mods)
        original = native_backups._read_model(o)
        self.assertEqual([row['name'] for row in original['entries']], ['A', 'a', 'a_backup'])
        names = o.list.names
        o.list.allMods = Mock(side_effect=[names, names[::-1]])
        o.list.calls.clear()
        revision = hashlib.sha256(wire(original)).hexdigest()
        result = native_backups.browse_native_mod_backups(o, {'expected_inventory_revision': revision})
        self.assertEqual(result['inventory_revision'], revision)
        self.assertEqual(result['backups'][0]['association']['status'], 'ambiguous')
        for name in names:
            self.assertEqual(o.list.calls.count(('getMod', name)), 2)

    def test_second_read_rejects_root_duplicate_count_and_same_count_identity_drift(self):
        for second in (['A', 'B'], ['A', 'A'], ['A'], ['A', 'C'], ['A', 'B', 'C']):
            with self.subTest(second=second):
                o = backup.FakeOrganizer([backup.FakeMod(n) for n in 'ABC'])
                o.list.allMods = Mock(side_effect=[['A', 'B'], second])
                if second == ['A', 'B']:
                    o.modsPath = Mock(side_effect=['G:\\Mods', 'H:\\Mods'])
                with self.assertRaises(RuntimeError):
                    native_backups.browse_native_mod_backups(o, {})

    def test_second_pass_releases_off_page_rows_and_checks_every_flag_and_path(self):
        class PathValue(str):
            pass

        paths, retained = [], []
        mods = [backup.FakeMod(str(i)) for i in range(512)]
        o = backup.FakeOrganizer(mods)

        def path(mod):
            value = PathValue(mod.values['absolutePath'])
            paths.append(weakref.ref(value))
            if len(paths) == 2 * len(mods):
                retained.append(sum(ref() is not None for ref in paths))
            return value

        for mod in mods:
            mod.absolutePath = lambda m=mod: path(m)
        native_backups.browse_native_mod_backups(o, {'limit': 1})
        self.assertEqual(len(paths), 2 * len(mods))
        self.assertLessEqual(retained[0], len(mods) + 2)
        for mod in mods:
            self.assertEqual(mod.calls, ['isBackup', 'isForeign', 'isOverwrite', 'isSeparator', 'name'] * 2)
        for field in ('isBackup', 'isForeign', 'isOverwrite', 'isSeparator', 'absolutePath'):
            with self.subTest(field=field):
                hidden = backup.FakeMod('Z')
                stable = backup.FakeMod('A_backup', backup=True)
                value = hidden.values[field]
                setattr(hidden, field, Mock(side_effect=[value, 'G:\\Mods\\Other' if field == 'absolutePath' else True]))
                with self.assertRaisesRegex(RuntimeError, 'changed during inspection'):
                    native_backups.browse_native_mod_backups(backup.FakeOrganizer([stable, hidden]), {'limit': 1})
