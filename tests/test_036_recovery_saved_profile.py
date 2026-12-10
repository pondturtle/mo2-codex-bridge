"""Archived list comparison with real Skyrim SE naming rules and no live reads."""

from unittest import TestCase

from mo2_codex_bridge.recovery_saved_profile import validate_recovery_saved_profile


class RecoverySavedProfileTests(TestCase):
    def setUp(self):
        self.before = {
            'mods': [
                {'name': 'Creation Club: ccTest', 'display_name': 'Local display: ccTest',
                 'foreign': True, 'overwrite': False, 'active': True, 'priority': 0},
                {'name': 'Enabled', 'foreign': False, 'overwrite': False, 'active': True, 'priority': 1},
                {'name': 'Disabled', 'foreign': False, 'overwrite': False, 'active': False, 'priority': 2},
            ],
            'plugins': [
                {'name': 'Skyrim.esm', 'active': True, 'priority': 0},
                {'name': 'ccTest.esl', 'active': True, 'priority': 1},
                {'name': 'On.esp', 'active': True, 'priority': 2},
                {'name': 'Off.esp', 'active': False, 'priority': 3},
            ],
        }
        self.saved = {
            'modlist.txt': b'# MO2\r\n-Disabled\r\n+ENABLED\r\n*Local display: ccTest\r\n',
            'loadorder.txt': b'# MO2\r\nSKYRIM.ESM\r\nccTest.esl\r\nOn.esp\r\nOff.esp\r\n',
            'plugins.txt': b'# MO2\r\n*On.esp\r\nOff.esp\r\n',
        }

    def verify(self, **files):
        return validate_recovery_saved_profile({**self.saved, **files}, self.before)

    def test_native_omissions_and_foreign_display_name_are_supported(self):
        self.verify()
        self.verify(**{'plugins.txt': b'*On.esp\r\n'})  # Visible but inactive plugin omitted.

    def test_native_stale_plugins_must_be_unstarred_in_both_lists(self):
        load_order = self.saved['loadorder.txt'] + b'Removed.esp\r\n'
        self.verify(**{'loadorder.txt': load_order, 'plugins.txt': self.saved['plugins.txt'] + b'Removed.esp\r\n'})
        with self.assertRaisesRegex(ValueError, 'unverified unavailable row'):
            self.verify(**{'loadorder.txt': load_order, 'plugins.txt': self.saved['plugins.txt'] + b'*Removed.esp\r\n'})
        with self.assertRaisesRegex(ValueError, 'unverified unavailable row'):
            self.verify(**{'loadorder.txt': load_order})

    def test_missing_active_ordinary_plugin_and_unproved_primary_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'plugin order or activation differs'):
            self.verify(**{'plugins.txt': b'# MO2\r\nOff.esp\r\n'})
        row = self.before['mods'][0]
        row.update(name='Unmanaged: ccTest', display_name='Local display: ccTest')
        with self.assertRaisesRegex(ValueError, 'plugin order or activation differs'):
            self.verify()

    def test_creation_club_omission_requires_an_unambiguous_archived_stem(self):
        self.before['plugins'].append({'name': 'ccTest.esp', 'active': False, 'priority': 4})
        with self.assertRaisesRegex(ValueError, 'plugin order or activation differs'):
            self.verify(**{'loadorder.txt': self.saved['loadorder.txt'] + b'ccTest.esp\r\n'})

    def test_inactive_primary_cannot_be_implicitly_enabled(self):
        self.before['plugins'][0]['active'] = False
        with self.assertRaisesRegex(ValueError, 'omitted primary disagrees'):
            self.verify()

    def test_mod_reorder_and_unproven_cached_spelling_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'mod order or activation differs'):
            self.verify(**{'modlist.txt': b'+ENABLED\r\n-Disabled\r\n*Local display: ccTest\r\n'})
        self.before['mods'][1]['name'] = 'SÃ¢ve'
        with self.assertRaisesRegex(ValueError, 'mod order or activation differs'):
            self.verify(**{'modlist.txt': '-Disabled\r\n+Sâve\r\n*Local display: ccTest\r\n'.encode()})

    def test_plugin_reorder_and_duplicates_are_rejected(self):
        with self.assertRaisesRegex(ValueError, 'plugin order or activation differs'):
            self.verify(**{'loadorder.txt': b'SKyrim.esm\r\nccTest.esl\r\nOff.esp\r\nOn.esp\r\n',
                           'plugins.txt': b'Off.esp\r\n*On.esp\r\n'})
        with self.assertRaisesRegex(ValueError, 'plugin lists disagree'):
            self.verify(**{'plugins.txt': b'*On.esp\r\n*ON.ESP\r\nOff.esp\r\n'})
