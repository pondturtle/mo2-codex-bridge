"""Commit Skyrim SE plugin changes through MO2 and verify its profile files.

MO2 2.5.2 setLoadOrder/setState omit the writePluginsList signal. Public
setPriority at an ordinary ESP's existing priority refreshes indexes and emits
that signal without changing order. Never write MO2's list files here.
"""
import codecs
import re
from collections.abc import Mapping
from contextlib import ExitStack
from itertools import zip_longest
from pathlib import Path

from . import profile_usage
from .game_capabilities import game_support
from .plugin_identity import plugin_filename_key
from .mod_persistence import MAX_PROFILE_LIST_BYTES
from .profile_usage import MAX_TOTAL_BYTES, decode_profile_text, observe_saved_lists, wait_for_profile_save


def require_known_activations(plugins):
    """A snapshot's inactive placeholder is not proof of a disabled choice."""
    for row in plugins:
        if row.get('activation_unknown') or type(row.get('active')) is not bool:
            raise ValueError('Plugin activation is unknown for ' + row['name'] + '. Check MO2 and refresh the snapshot.')


_WRITE_UNSAFE = 'plugin_name_write_unsafe'
_RELOAD_UNSAFE = 'plugin_name_reload_unsafe'
_INVALID_ROW = re.compile(r'[\x00-\x1f\x7f-\x9f\ufeff]')
_CHECK_SAVED = re.compile(rb'[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]|\r(?!\n)|\*[# *]|(?:^|\n) +#')


def has_save_anchor(rows, primary):
    """Snapshot equivalent of MO2's nonprimary ESP save signal candidate."""
    return any(row['name'].casefold().endswith('.esp') and not row['master']
               and plugin_filename_key(row['name']) not in primary for row in rows)


def _system_encoding():
    if profile_usage._SYSTEM_ENCODING == 'mbcs':
        import ctypes
        return 'cp' + str(ctypes.windll.kernel32.GetACP())
    return profile_usage._SYSTEM_ENCODING


def _name_risk(name, active, primary):
    # UIBase 44201d70f7 forEachLineInFile trims loadorder.txt rows and
    # skips comments. Primaries also appear in this UTF-8 list.
    if not name or name[0] in '#* ' or name.endswith(' ') or _INVALID_ROW.search(name):
        return _WRITE_UNSAFE
    try:
        utf8 = name.encode('utf-8')
        if plugin_filename_key(name) in primary:
            return None
        # CreationGamePlugins::writePluginList (0076e5431b, approximate)
        # uses the system encoder for inactive rows as well as starred rows.
        native = name.encode(profile_usage._SYSTEM_ENCODING)
        if codecs.BOM_UTF8 in native or native.decode(profile_usage._SYSTEM_ENCODING) != name:
            return _WRITE_UNSAFE
    except (UnicodeError, LookupError):
        return _WRITE_UNSAFE
    if native != utf8:
        try:
            native.decode('utf-8')
        except UnicodeDecodeError:
            # readPluginList sends file input through a system encoder.
            # On 2.5.2 an unrecognized starred name can return inactive.
            # Do not call the native reader as a probe, it changes live state.
            return _RELOAD_UNSAFE if active else None
        # The same bytes identify a different UTF-8 name. The saved-list
        # parser cannot verify such an alias even for an inactive row.
        return _WRITE_UNSAFE
    return None


def _plain_name(name):
    return name and name.isascii() and name[0] not in ' #*' and name[-1] != ' ' and name.isprintable()


def require_safe_reload(organizer, rows, saved):
    require_safe_plugin_names(organizer, rows)
    require_safe_saved_names(organizer, saved)


def _name_issues(organizer, states, saved=None, primary=None):
    """Use exact spellings. Only exceptional rows need casing or codec work."""
    if isinstance(states, Mapping):
        rows = states.items()
    else:
        rows = ((row['name'], None if row.get('activation_unknown') else row.get('active')) for row in states)
    candidates = None
    for name, active in rows:
        if _plain_name(name):
            continue
        if candidates is None:
            candidates = {}
        # A prospective plugin can be newly visible with an unknown choice.
        if name not in candidates or active is not False:
            candidates[name] = (active, None, active is not False)
    if saved is not None:
        for name, status in saved.values():
            if _plain_name(name):
                continue
            if candidates is None:
                candidates = {}
            live, _, at_risk = candidates.get(name, (None, None, False))
            stored = status == 'enabled'
            candidates[name] = (live, stored, at_risk or stored)
    if candidates is None:
        return
    if primary is None:
        primary = set(map(plugin_filename_key, organizer.managedGame().primaryPlugins()))
    for name, (live, stored, at_risk) in candidates.items():
        reason = _name_risk(name, at_risk, primary)
        if reason:
            yield dict(plugin=name, reason=reason, live_active=live, saved_active=stored)


def plugin_name_risks(organizer, states, *, limit=1, saved=None, primary=None):
    """Bounded warnings independent of whether the current rows match."""
    counts, examples = {}, []
    for issue in _name_issues(organizer, states, saved, primary):
        reason = issue['reason']
        counts[reason] = counts.get(reason, 0) + 1
        if len(examples) < limit:
            examples.append(issue)
    if counts:
        return dict(encoding=_system_encoding(), counts=counts, examples=examples,
                    examples_truncated=sum(counts.values()) > len(examples))


def plugin_name_warning(reasons):
    effects = []
    if _WRITE_UNSAFE in reasons:
        effects.append('MO2 may lose or change a filename on save.')
    if _RELOAD_UNSAFE in reasons:
        effects.append('MO2 may lose activation on refresh or restart.')
    return ' '.join(effects)


def _unsafe_name(reason, plugin=None):
    encoding = _system_encoding()
    if plugin is None:
        message = f'Cannot verify the saved plugin names in {encoding}. Check plugins.txt before continuing.'
    else:
        action = 'save this plugin name' if reason == _WRITE_UNSAFE else 'reload this active plugin'
        message = f'MO2 cannot reliably {action} with {encoding}: {plugin}. ' + plugin_name_warning((reason,))
    error = ValueError(message)
    error.bridge_failure = dict(reason=reason, encoding=encoding,
                                next_read_only_check={'action': 'profile_state_diff', 'params': {'compact': True}})
    if plugin is not None:
        error.bridge_failure['plugin'] = plugin
    return error


def require_safe_plugin_names(organizer, states):
    """Check a projected name-to-bool map or iterable of snapshot rows."""
    for issue in _name_issues(organizer, states):
        raise _unsafe_name(issue['reason'], issue['plugin'])


def require_safe_saved_names(organizer, plugins_bytes, *, deactivating=None):
    """Check saved activation independently of a possibly already repaired live list."""
    if plugins_bytes and plugins_bytes.isascii() and not _CHECK_SAVED.search(plugins_bytes):
        return
    try:
        rows = plugin_file_lines(plugins_bytes, 'plugins.txt')
    except ValueError as cause:
        raise _unsafe_name(_RELOAD_UNSAFE) from cause
    states = {}
    for row in rows:
        name = row.removeprefix('*')
        active = row.startswith('*') and name != deactivating
        states[name] = active or states.get(name, False)
    require_safe_plugin_names(organizer, states)


class PluginPersistence:
    def __init__(self, organizer, mobase, wait_until, *, verify_only=False):
        self.o, self.m, self.wait = organizer, mobase, wait_until
        self.profile = (organizer.profileName(), organizer.profilePath())
        self.pl = organizer.pluginList()
        if not callable(wait_until) or not callable(getattr(self.pl, 'setPriority', None)):
            raise RuntimeError('Plugin persistence support unavailable; no plugin changes made')
        # This verifier implements Skyrim SE asterisk plugin-list semantics.
        game = organizer.managedGame()
        if not game_support(game, mobase)['supported']:
            raise RuntimeError('Verified plugin persistence supports Skyrim SE only with PluginsTxt')
        self.primary = set(map(plugin_filename_key, game.primaryPlugins()))
        # An unchanged request never signals MO2 to save. Keep the same
        # game restrictions and live checks without requiring a writable ESP.
        if verify_only:
            self.anchor = None
            return
        self.anchor = next((n for n in self.pl.pluginNames()
                            if n.casefold().endswith('.esp')
                            and plugin_filename_key(n) not in self.primary
                            and not self.pl.isMasterFlagged(n)
                            and not self.pl.hasMasterExtension(n)), None)
        if self.anchor is None:
            raise RuntimeError('No ordinary ESP available for a safe MO2 save signal; no plugin changes made')

    def check_profile(self):
        if (self.o.profileName(), self.o.profilePath()) != self.profile:
            raise RuntimeError('Profile changed during plugin commit; inspect both profiles before retrying')

    def check_activations(self, active, *, stage='during commit'):
        # MISSING and future enum values are neither ACTIVE nor INACTIVE.
        state = self.m.PluginState
        for name, enabled in active.items():
            if type(enabled) is not bool or self.pl.state(name) != (state.ACTIVE if enabled else state.INACTIVE):
                raise RuntimeError(f'MO2 plugin state is unavailable or changed {stage} for ' + name
                                   + '. Inspect live and saved state before retrying.')

    def check_live(self, order, active, *, stage='during commit'):
        self.check_profile()
        self.check_activations(active, stage=stage)
        # Source order is arbitrary. Sorting alone masks gaps, ties and
        # missing names with priority -1. Require one exact row per slot.
        names = self.pl.pluginNames()
        if len(names) == len(order):
            seen = bytearray(len(order))
            for name in names:
                i = self.pl.priority(name)
                if type(i) is not int or not 0 <= i < len(order) or seen[i] or order[i] != name:
                    break
                seen[i] = 1
            else:
                return
        raise RuntimeError(f'MO2 plugin inventory or order changed {stage}. Inspect live state before retrying.')

    def indexes_match(self, order, active):
        enabled = [n for n in order if active[n]]
        return (all(self.pl.loadOrder(n) == i for i, n in enumerate(enabled))
                and all(self.pl.loadOrder(n) == -1 for n in order if not active[n]))

    def commit(self, order, active, *, before_write=None, reuse_saved=False, verify_locks=None):
        if self.anchor is None:
            raise RuntimeError('A verification-only plugin check cannot commit changes')
        order = list(order)
        active = dict(active)
        if len(order) != len(active) or set(order) != active.keys():
            raise RuntimeError('The plugin commit requires an exact activation choice for each plugin')
        require_safe_plugin_names(self.o, active)

        def check_live():
            self.check_live(order, active)

        def indexes_match():
            return self.indexes_match(order, active)

        check_live()
        existing = self.matching_native_saved_bytes(order, active) if reuse_saved and indexes_match() else None
        if existing is not None:
            # A removal with unchanged plugin rows can use the native save
            # after refresh. A second setPriority would rebuild the same state.
            with ExitStack() as pins:
                if self.matching_native_saved_bytes(order, active, pins=pins) != existing:
                    raise RuntimeError('Existing saved plugin state changed during verification')
                if verify_locks is not None:
                    verify_locks()
                if not indexes_match():
                    raise RuntimeError('Existing saved plugin state changed during verification')
                check_live()
            return {'persisted': True, 'verified_files': ['loadorder.txt', 'plugins.txt'],
                    'reused_saved_plugin_lists': True,
                    'commit_method': 'MO2 saved plugin lists already matched'}
        if self.anchor not in active:
            raise RuntimeError('Save anchor disappeared; plugin persistence is unconfirmed')
        # Never pass a transiently wrong getter value back as a move.
        priority = order.index(self.anchor)
        native_priority = self.pl.priority(self.anchor)
        if type(native_priority) is not int or native_priority != priority:
            raise RuntimeError('Save anchor priority changed; plugin persistence is unconfirmed')
        if before_write is not None:
            before_write()
            check_live()
        if not game_support(self.o.managedGame(), self.m)['supported']:
            raise RuntimeError('Managed game or load order mechanism changed before the save signal')
        if self.pl.setPriority(self.anchor, priority) is False:
            raise RuntimeError('MO2 rejected the save signal; plugin persistence is unconfirmed')
        check_live()
        if not indexes_match():
            raise RuntimeError('MO2 derived plugin indexes differ from requested order; persistence is unconfirmed')

        if verify_locks is not None:
            verify_locks()
        reason = ['Profile files have not been saved']

        first = True

        def saved(*, pins=None):
            nonlocal first
            # Walk the full live model at entry, when disk catches up and
            # after the waiter returns. Each possible match reads both files.
            matches, why = self.saved_matches(order, active, pins=pins)
            if pins is not None and verify_locks is not None:
                verify_locks()
            if first or matches or pins is not None:
                check_live()
            first = False
            reason[0] = why
            return matches

        waited = wait_for_profile_save(self.wait, self.profile[1], self.check_profile, saved)
        # Native save can finish after the last poll and before the waiter
        # returns. Always recheck the plan and saved bytes without another write.
        # Keep the final readers through lock, live and index checks only.
        with ExitStack() as pins:
            if not saved(pins=pins):
                if not waited:
                    raise RuntimeError('MO2 plugin changes applied in memory but saving was not confirmed: '
                                       + reason[0] + '. Inspect live state before retrying; no automatic rollback was attempted.')
                raise RuntimeError('Saved plugin state changed after verification: ' + reason[0])
            if not indexes_match():
                raise RuntimeError('MO2 derived plugin indexes changed after verification; inspect live state before retrying')
        return {'persisted': True, 'verified_files': ['loadorder.txt', 'plugins.txt'],
                'commit_method': 'MO2 setPriority at unchanged ESP priority'}

    def matching_native_saved_bytes(self, order, active, *, pins=None):
        """Allow the no-write path only for exact, unambiguous native ASCII rows."""
        self.check_profile()
        profile = Path(self.profile[1])
        if not profile.is_absolute():
            return None
        names = ('loadorder.txt', 'plugins.txt')
        budget = [MAX_TOTAL_BYTES]
        try:
            loadorder = [name.encode('ascii') for name in order]
            plugins = [(b'*' if active[name] else b'') + encoded for name, encoded in zip(order, loadorder)
                       if plugin_filename_key(name) not in self.primary]
            pair = observe_saved_lists(profile, names, budget, organizer=self.o, pins=pins)
            observed = tuple(pair[name][:2] for name in names)
        except (OSError, ValueError):
            return None
        for (_, data), expected in zip(observed, (loadorder, plugins)):
            if not data or not data.isascii() or b'\x00' in data:
                return None
            native = data.replace(b'\r\n', b'\n')
            if b'\r' in native or [row for row in native.split(b'\n') if row and not row.startswith(b'#')] != expected:
                return None
        return observed

    def saved_matches(self, order, active, *, pins=None):
        """Read-only saved-state check; safe to combine with another Qt waiter."""
        self.check_profile()
        expected = list(map(plugin_filename_key, order))
        states = {plugin_filename_key(n): enabled for n, enabled in active.items()}
        try:
            pair = observe_saved_lists(self.profile[1], ('loadorder.txt', 'plugins.txt'),
                                       [2 * MAX_PROFILE_LIST_BYTES], file_limit=MAX_PROFILE_LIST_BYTES,
                                       organizer=self.o, pins=pins)
            loadorder = plugin_file_lines(pair['loadorder.txt'][1], 'loadorder.txt')
            plugins = plugin_file_lines(pair['plugins.txt'][1], 'plugins.txt')
        except (OSError, ValueError) as error:
            return False, 'Profile files cannot be read: ' + str(error)
        self.check_profile()
        return saved_plugin_rows_match(loadorder, plugins, expected, states, self.primary)


def plugin_file_lines(data, name):
    text = decode_profile_text(data, name)[0]
    rows = []
    for line in text.split('\n'):
        value = line.strip(' \t\r\v\f')
        if value.startswith('#'):
            if name == 'plugins.txt' and not line.startswith('#'):
                raise ValueError('An indented comment in plugins.txt is ambiguous')
        elif value:
            rows.append(value)
    return rows


def saved_plugin_rows_match(loadorder, plugins, expected, states, primary):
    """Compare Skyrim SE native list rows against a previously observed live state."""
    for saved, wanted in zip_longest(loadorder, expected):
        if (plugin_filename_key(saved) if saved is not None else None) != wanted:
            return False, f'loadorder.txt differs at saved row {saved!r}, expected {wanted!r}'
    entries = [plugin_filename_key(n[1:] if n.startswith('*') else n) for n in plugins]
    listed = set(entries)
    if len(entries) != len(listed) or any(n not in states for n in entries):
        return False, 'plugins.txt contains duplicate or unexpected plugins'
    if entries != [n for n in expected if n in listed]:
        return False, 'plugins.txt order differs from the requested order'
    written = {n: line.startswith('*') for n, line in zip(entries, plugins)}
    for name, is_active in states.items():
        if name not in written:
            if name not in primary:
                state = 'active' if is_active else 'inactive'
                return False, f'plugins.txt is missing an {state} plugin: ' + name
        elif written[name] != is_active:
            return False, 'plugins.txt activation differs from the request: ' + name
    return True, ''
