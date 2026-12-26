"""Read back MO2 native saved mod order without writing profile lists."""
from itertools import zip_longest

from .common import contained_path
from .plugin_identity import plugin_filename_key
from .profile_usage import decode_profile_text, observe_saved_lists, wait_for_profile_save


MAX_PROFILE_LIST_BYTES = 16 * 1024 * 1024


def verify_saved_order(wait, folder, guard, observe, reason):
    """Common priority/toggle wait. Only negative probes may skip full proof."""
    first = True

    def poll():
        nonlocal first
        guard()
        full, first = first, False
        return observe(full, False)

    waited = wait_for_profile_save(wait, folder, guard, poll)
    # Qt may have processed another event, or the save may have landed
    # right at the deadline. The poll result alone never establishes success.
    guard()
    if not observe(True, True):
        if not waited:
            raise RuntimeError('MO2 saved modlist.txt was not confirmed: '
                               + reason[0] + '. Inspect live state before retrying; no rollback was attempted.')
        raise RuntimeError('Saved modlist changed after verification: ' + reason[0])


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

    def read_saved_bytes(self, *, pins=None):
        self.check_profile()
        observed = observe_saved_lists(self.profile[1], ('modlist.txt',), [MAX_PROFILE_LIST_BYTES],
                                       file_limit=MAX_PROFILE_LIST_BYTES, organizer=self.o, pins=pins)
        self.check_profile()
        return observed['modlist.txt'][1]

    @staticmethod
    def expected_rows(mods):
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
        return expected

    @staticmethod
    def saved_rows(data):
        text = decode_profile_text(data, 'modlist.txt')[0]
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
                raise ValueError('modlist.txt has an empty or duplicate mod: ' + key)
            seen.add(key)
            actual.append((marker, key))
        return actual

    @classmethod
    def saved_matches(cls, data, mods):
        return cls._compare_saved(data, cls.expected_rows(mods), cls.saved_rows)

    @staticmethod
    def _compare_saved(data, expected, parse):
        try:
            actual = parse(data)
        except ValueError as error:
            return False, 'modlist.txt cannot be read: ' + str(error)
        for saved_row, expected_row in zip_longest(actual, expected):
            if saved_row != expected_row:
                saved = ''.join(saved_row) if saved_row else '(end of list)'
                planned = ''.join(expected_row) if expected_row else '(end of list)'
                return False, f'modlist.txt differs at saved row {saved!r}, expected {planned!r}'
        return True, ''

    def verify(self, mods, check_live, *, plugin_check=None, final_check=None, final_pins=None,
               check_pending=None):
        reason = ['Saved mod order has not matched the planned state']
        prior_bytes = prior_rows = pending_order = None

        def parse(data):
            # Reuse only parsing, within this wait. Every observation still
            # opens the files afresh and rebuilds the expected rows from the
            # current plan. Bound retained bytes and row count separately.
            nonlocal prior_bytes, prior_rows
            if type(data) is bytes and data == prior_bytes:
                return prior_rows
            prior_bytes = prior_rows = None
            rows = self.saved_rows(data)
            if type(data) is bytes and len(data) <= 256 * 1024 and len(rows) <= 4096:
                prior_bytes, prior_rows = data, rows
            return rows

        def saved(checked, final):
            nonlocal pending_order
            if not checked and pending_order is not None:
                # An unchanged list still contains the unavailable row. Skip
                # only negative probes. Never reuse this for a final check.
                try:
                    order = observe_saved_lists(self.profile[1], ('loadorder.txt',), [MAX_PROFILE_LIST_BYTES],
                                                file_limit=MAX_PROFILE_LIST_BYTES, organizer=self.o)
                except (OSError, ValueError):
                    return False
                if order['loadorder.txt'][1] == pending_order:
                    return False
                pending_order = None
                checked = True
            view = check_live() if checked else None
            if final and final_check:
                final_check(view)
            # The setter can rewrite every list. Pin the three together after
            # expensive header/provider proof. On repeated modlist misses read
            # the pending file only, with a combined observation on success.
            if not checked or not plugin_check:
                try:
                    # No handle may survive a poll or an event-loop wait.
                    data = self.read_saved_bytes(pins=final_pins if final else None)
                    matches, reason[0] = self._compare_saved(data, self.expected_rows(mods), parse)
                except (OSError, ValueError) as error:
                    reason[0] = 'modlist.txt cannot be read: ' + str(error)
                    if check_pending:
                        raise
                    return False
                if check_pending:
                    check_pending(data, settled=matches)
                if not matches:
                    return False
                if not checked:
                    view = check_live()
            if plugin_check:
                names = ('modlist.txt', 'plugins.txt', 'loadorder.txt')
                try:
                    lists = observe_saved_lists(self.profile[1], names, [3 * MAX_PROFILE_LIST_BYTES],
                                                file_limit=MAX_PROFILE_LIST_BYTES, organizer=self.o)
                    matches, reason[0] = self._compare_saved(lists['modlist.txt'][1], self.expected_rows(mods), parse)
                    if matches:
                        exact = plugin_check(view, {key: data for key, (_, data, _) in lists.items()}, final=final)
                        if not exact and not final:
                            # A compatible inactive pair can precede MO2's
                            # clean save. At the deadline the caller reports
                            # residual rows separately from the verified mod.
                            matches = False
                            if len(lists['loadorder.txt'][1]) <= 256 * 1024:
                                pending_order = lists['loadorder.txt'][1]
                except (OSError, ValueError) as error:
                    reason[0] = 'Saved profile lists could not be verified: ' + str(error)
                    return False
                self.check_profile()
            return matches

        verify_saved_order(self.wait, self.profile[1], self.check_profile, saved, reason)
        return {'modlist_persisted': True, 'verified_mod_files': ['modlist.txt']}


class ArchiveModSaves:
    """Track only complete left-pane states issued by this archive job.

    Profile::writeModlist queues writes. A later write can supersede an
    earlier one, but once observed it cannot legitimately run backwards.
    Never construct permission from the latest unverified live view.
    """
    def __init__(self, mods):
        self.pending = [ModListPersistence.expected_rows(mods)]
        self.last = None

    def staged(self, mods):
        # Called once, after checking unchanged old rows and a disabled addition.
        expected = ModListPersistence.expected_rows(mods)
        if self.last is None:
            self.pending.append(expected)
        elif self.pending[-1] != expected:
            raise RuntimeError('Saved mod order changed during the installer refresh')

    def before_first_refresh(self, data, staged):
        # Synchronous adapters expose no usable model before refresh. MO2
        # owns the insertion position. Only the new disabled row may differ.
        rows = ModListPersistence.saved_rows(data)
        addition = ('-', plugin_filename_key(staged['name']))
        if ('+', addition[1]) in rows:
            staged['active_when_staged'] = True
            staged['activation_evidence'] = 'saved_modlist_before_refresh'
            raise RuntimeError('Native installer unexpectedly enabled the new mod before activation preflight')
        if rows == self.pending[0]:
            return
        if addition not in rows or [row for row in rows if row != addition] != self.pending[0]:
            raise RuntimeError('Saved mod order changed or activation differs after installation')
        self.pending = [rows]
        self.last = data

    def issued(self, name, *, priority=None, active=None):
        rows = self.pending[-1].copy()
        key = plugin_filename_key(name)
        index = next(i for i, row in enumerate(rows) if row[1] == key)
        if priority is None:
            rows[index] = ('+' if active else '-', key)
        else:
            # Saved order runs from highest priority down.
            entry = rows.pop(index)
            rows.insert(len(rows) - priority, entry)
        if rows != self.pending[-1]:
            self.pending.append(rows)

    def check(self, data, *, settled=False):
        if self.last == data and (not settled or len(self.pending) == 1):
            return
        rows = ModListPersistence.saved_rows(data)
        if rows not in self.pending or (settled and rows != self.pending[-1]):
            error = RuntimeError('Saved mod order changed or activation differs from the authorized archive steps')
            error.bridge_failure = {'reason': 'saved_mod_choices_changed',
                                    'next_read_only_check': {'action': 'profile_state_diff', 'params': {}}}
            raise error
        del self.pending[:self.pending.index(rows)]
        self.last = data
