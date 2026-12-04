"""Use physical Windows filename identity for plugin dependencies."""
import ctypes
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from mo2_codex_bridge.plugin_identity import plugin_filename_key
from test_operation_fixes import OperationFixture


STRASSE = 'Strasse.esm'
SHARP_S = 'Stra\u00dfe.esm'


class FilenameIdentityTests(unittest.TestCase):
    @unittest.skipUnless(os.name == 'nt', 'uses the Windows ordinal comparison')
    def test_windows_ordinal_equivalence_for_ordinary_and_nonexpanding_names(self):
        from ctypes import wintypes

        compare = ctypes.WinDLL('kernel32.dll').CompareStringOrdinal
        compare.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int, wintypes.BOOL]
        compare.restype = ctypes.c_int
        for first, second, expected in (
            ('Library.ESM', 'library.esm', True),
            ('\u0158ada.esm', '\u0159ADA.ESM', True),
            (STRASSE, SHARP_S, False),
            ('of\ufb01ce.esm', 'office.esm', False),
            ('R\u00e9sum\u00e9.esm', 'Re\u0301sume\u0301.esm', False),
            ('\U00010400.esm', '\U00010428.esm', False),
        ):
            with self.subTest(first=first, second=second):
                self.assertEqual(compare(first, -1, second, -1, True) == 2, expected)
                self.assertEqual(plugin_filename_key(first) == plugin_filename_key(second), expected)

    @unittest.skipUnless(os.name == 'nt', 'uses real Windows filename aliases')
    def test_windows_paths_preserve_unicode_distinction_and_accented_alias(self):
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            (root / STRASSE).write_bytes(b'plain')
            (root / SHARP_S).write_bytes(b'sharp s')
            (root / '\u0158ada.esm').write_bytes(b'accented')
            self.assertEqual((root / STRASSE).read_bytes(), b'plain')
            self.assertEqual((root / SHARP_S).read_bytes(), b'sharp s')
            self.assertEqual((root / '\u0159ADA.ESM').read_bytes(), b'accented')


class PluginIdentityTests(OperationFixture):
    def setUp(self):
        super().setUp()
        self.registry['A'][STRASSE] = {'masters': [], 'master': True, 'light': False}
        self.registry['A']['Child.esp']['masters'] = [SHARP_S]
        self.refresh()
        self.organizer.pl.write_files()

    def test_diagnostics_and_direct_enable_refuse_false_alias(self):
        report = self.ops.dispatch('diagnostics', {})
        self.assertIn({'type': 'missing_or_disabled_master', 'plugin': 'Child.esp', 'master': SHARP_S},
                      report['problems'])
        self.organizer.pl.active.remove('Child.esp')
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        before = (self.root / 'profile/plugins.txt').read_bytes()
        with patch.object(self.organizer.pl, 'setState') as setter:
            with self.assertRaisesRegex(ValueError, 'Enable required masters first'):
                self.change('set_plugin_active', plugin='Child.esp', active=True)
            setter.assert_not_called()
        self.assertEqual((self.root / 'profile/plugins.txt').read_bytes(), before)

    def test_direct_enable_accepts_case_alias_while_preserving_other_plugin(self):
        self.registry['A'][SHARP_S] = {'masters': [], 'master': True, 'light': False}
        self.registry['A']['Child.esp']['masters'] = ['STRA\u00dfE.ESM']
        self.refresh()
        self.organizer.pl.active.remove('Child.esp')
        self.organizer.pl.refresh_indexes()
        self.organizer.pl.write_files()
        result = self.change('set_plugin_active', plugin='Child.esp', active=True)
        self.assertTrue(result['persisted'])
        self.assertEqual(self.organizer.pl.active, {'Master.esm', 'Child.esp', STRASSE, SHARP_S})
        self.assertEqual(self.ops.dispatch('diagnostics', {})['problems'], [])

    def test_prospective_install_does_not_activate_with_false_master_alias(self):
        self.new_specs = {'Added.esp': {'masters': [SHARP_S], 'master': False, 'light': False}}
        self.registry['A']['Child.esp']['masters'] = ['Master.esm']
        self.refresh()
        self.organizer.pl.write_files()
        with self.assertRaisesRegex(ValueError, 'Prospective activation has a missing or disabled master'):
            self.install_change(active=True)
        self.assertNotIn('New version', self.organizer.ml.active)
        self.assertNotIn('Added.esp', self.organizer.pl.active)
