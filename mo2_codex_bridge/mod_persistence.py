"""Read back MO2 native saved mod order without writing profile lists."""
from itertools import zip_longest
from pathlib import Path

from .common import contained_path
from .plugin_identity import plugin_filename_key


MAX_PROFILE_LIST_BYTES = 16 * 1024 * 1024


class ModListPersistence:
    def __init__(self, organizer, wait_until):
        if not callable(wait_until):
            raise RuntimeError('Mod-list verification waiter unavailable; no changes made')
        self.o, self.wait = organizer, wait_until
        self.profile = (organizer.profileName(), organizer.profilePath())
        self.path = contained_path(self.profile[1], 'modlist.txt')
        if not self.path.is_file():
            raise RuntimeError('Saved modlist.txt is unavailable; no changes made')

    def check_profile(self):
        if (self.o.profileName(), self.o.profilePath()) != self.profile:
            raise RuntimeError('Profile changed during mod-list verification')
        if contained_path(self.profile[1], 'modlist.txt') != self.path:
            raise RuntimeError('Mod-list destination changed during verification')

    def read_saved_bytes(self):
        self.check_profile()
        with self.path.open('rb') as stream:
            data = stream.read(MAX_PROFILE_LIST_BYTES + 1)
        if len(data) > MAX_PROFILE_LIST_BYTES:
            raise ValueError('modlist.txt exceeds the verification size limit')
        return data

    @staticmethod
    def saved_matches(data, mods):
        # MO2 writes descending priorities. Its native writer excludes automatic
        # priority entries (backup/Overwrite); snapshots likewise exclude them.
        expected = []
        names = set()
        for mod in sorted(mods, key=lambda item: item['priority'], reverse=True):
            if mod['overwrite']:
                continue
            # MO2 writes the display name for foreign entries, whose internal
            # names are only used by the API to identify the mod.
            name = plugin_filename_key(mod.get('display_name', mod['name']) if mod['foreign'] else mod['name'])
            if name in names:
                raise ValueError('Duplicate mod identity in saved-state verification')
            names.add(name)
            expected.append(('*' if mod['foreign'] else '+' if mod['active'] else '-', name))
        text = data.decode('utf-8-sig')
        actual = []
        seen = set()
        for line in text.split('\n'):
            line = line.strip(' \t\r\v\f')
            if not line or line.startswith('#'):
                continue
            # MO2's reader also accepts legacy lines with no activation mark.
            marker, name = (line[0], line[1:].strip(' \t\r\v\f')) if line[0] in '+-*' else ('+', line)
            key = plugin_filename_key(name)
            if not key or key in seen:
                return False, 'modlist.txt has an empty or duplicate mod: ' + key
            seen.add(key)
            actual.append((marker, key))
        for saved_row, expected_row in zip_longest(actual, expected):
            if saved_row != expected_row:
                saved = ''.join(saved_row) if saved_row else '(end of list)'
                planned = ''.join(expected_row) if expected_row else '(end of list)'
                return False, f'modlist.txt differs at saved row {saved!r}, expected {planned!r}'
        return True, ''

    def verify(self, mods, check_live):
        reason = ['Saved mod order has not matched the planned state']

        def saved():
            self.check_profile()
            check_live()
            try:
                matches, reason[0] = self.saved_matches(self.read_saved_bytes(), mods)
            except (OSError, ValueError) as error:
                reason[0] = 'modlist.txt cannot be read: ' + str(error)
                return False
            return matches

        waited = self.wait(saved, 5000)
        # Qt may process more events or return before the poll notices the save.
        # A fresh read must prove the live plan and disk state in either case.
        if not saved():
            if not waited:
                raise RuntimeError('MO2 saved modlist.txt was not confirmed: '
                                   + reason[0] + '. Inspect live state before retrying; no rollback was attempted.')
            raise RuntimeError('Saved modlist changed after verification: ' + reason[0])
        return {'modlist_persisted': True, 'verified_mod_files': ['modlist.txt']}
