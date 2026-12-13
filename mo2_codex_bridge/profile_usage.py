"""Read-only saved profile usage and explicitly current active-plugin evidence.

MO2 2.5.2 profile.cpp doWriteModlist/refreshModStatus write UTF-8 and read
trimmed + (enabled), - (disabled), * (foreign) and legacy bare names (enabled).
No profile object is constructed, switched, refreshed, saved or flushed here.
"""
import hashlib
import json
import os
import stat
from collections import Counter
from contextlib import ExitStack, closing, contextmanager, nullcontext
from itertools import islice
from pathlib import Path

from .conflict_scan import _TreeWatch
from .nexus_archive import _DOWNLOAD_CHANGES
from .nexus_file_identity import pin_directory, pinned_path_change_signature
from .plugin_identity import plugin_filename_key, windows_name_key

MAX_PROFILES = 128
MAX_PROFILE_ENTRIES = 256
MAX_MODLIST_BYTES = 2 * 1024 * 1024
MAX_TOTAL_BYTES = 8 * 1024 * 1024
MAX_LINES = 50000
MAX_MODS = 10000
MAX_PLUGINS = 4096
MAX_REPORTED_PLUGINS = 128
MAX_DEPENDENTS = 128
_REPARSE = 0x400


def _bounded(values, maximum, label):
    result = list(islice(iter(values), maximum + 1))
    if len(result) > maximum:
        raise ValueError(label + ' exceeds the report limit')
    return result


def _plain_name(value):
    return (isinstance(value, str) and bool(value) and value == value.strip()
            and len(value) <= 255 and value not in {'.', '..'}
            and not any(char in '<>:"/\\|?*\x00' or ord(char) < 32 for char in value)
            and not value.endswith(('.', ' ')))


def _lexical(path):
    return os.path.normcase(os.path.normpath(os.path.abspath(str(path))))


def _safe_stat(path, directory=False):
    """Inspect components before opening; never resolve a discovered link."""
    path = Path(path).absolute()
    for part in reversed((path, *path.parents)):
        value = part.lstat()
        if (stat.S_ISLNK(value.st_mode)
                or getattr(value, 'st_file_attributes', 0) & _REPARSE):
            raise ValueError('Linked or reparse paths are not read')
    value = path.lstat()
    expected = stat.S_ISDIR if directory else stat.S_ISREG
    if not expected(value.st_mode):
        raise ValueError('Expected a regular ' + ('directory' if directory else 'file'))
    return value


def _signature(value):
    # Windows path/handle st_ctime semantics differ across Python versions.
    # Compare identity, size, mtime and link count consistently instead.
    return (value.st_dev, value.st_ino, value.st_size,
            value.st_mtime_ns, value.st_nlink)


def _read_saved(path, budget, *, file_limit=None):
    if file_limit is None:
        file_limit = MAX_MODLIST_BYTES
    before = _safe_stat(path)
    if before.st_nlink != 1:
        raise ValueError('Saved profile file has hard links: ' + path.name)
    if before.st_size > file_limit:
        raise ValueError('Saved profile file exceeds the per-file size limit: ' + path.name)
    if before.st_size > budget[0]:
        raise ValueError('Saved profile file exceeds the remaining total read budget: ' + path.name)
    # A bounded read, followed by handle/path identity and metadata checks. These
    # are observations, not a lock or an atomic snapshot against other writers.
    with path.open('rb') as stream:
        opened = os.fstat(stream.fileno())
        if opened.st_nlink != 1 or _signature(opened) != _signature(before):
            raise ValueError('Saved profile file changed before it could be read: ' + path.name)
        # The verified size already fits both budgets. Read one extra byte
        # to detect growth without allocating the whole file-size limit.
        data = stream.read(opened.st_size + 1)
        budget[0] -= len(data)
        after_handle = os.fstat(stream.fileno())
    after_path = _safe_stat(path)
    if (len(data) != before.st_size or _signature(after_handle) != _signature(before)
            or _signature(after_path) != _signature(before)):
        raise ValueError('Saved profile file changed while being read: ' + path.name)
    return data


def _aliases(name):
    result = set()
    for source, target in [('cp1252', 'utf-8'), ('utf-8', 'cp1252')]:
        try:
            value = name.encode(source).decode(target)
            if value != name:
                result.add(windows_name_key(value))
        except UnicodeError:
            pass
    return result


def _saved_state(data, target):
    rows = data.split(b'\n')
    if len(rows) > MAX_LINES:
        raise ValueError('Saved modlist exceeds the line limit')
    entries = {}
    for index, raw in enumerate(rows):
        line = raw.strip(b' \t\r\n\v\f')
        if line.startswith(b'\xef\xbb\xbf'):
            # The native writer has no BOM. A BOM on the initial comment line
            # cannot establish any state; a BOM before data remains uncertain.
            tail = line[3:].strip(b' \t\r\n\v\f')
            if index == 0 and (not tail or tail.startswith(b'#')):
                continue
            raise ValueError('A byte order mark before saved data is not verified')
        if not line or line.startswith(b'#'):
            continue
        marker = chr(line[0]) if line[0] in b'+-*' else None
        encoded = (line[1:] if marker else line).strip(b' \t\r\n\v\f')
        name = encoded.decode('utf-8', errors='strict')
        # Foreign labels may contain a colon, and a native name may itself
        # begin with + or *. Do not apply regular-folder validation to them.
        if not name or len(name) > 1024 or any(ord(char) < 32 for char in name):
            raise ValueError('Saved modlist contains an invalid or empty name')
        key = windows_name_key(name)
        if key in entries:
            raise ValueError('Saved modlist contains duplicate or case-alias names')
        entries[key] = (name, marker)
    target_key = windows_name_key(target)
    target_aliases = _aliases(target)
    if any(key in target_aliases or target_key in _aliases(name)
           for key, (name, _) in entries.items()):
        raise ValueError('Saved mod name has an unproved encoding alias')
    if target_key not in entries:
        return {'state': 'absent', 'marker': None}
    name, marker = entries[target_key]
    if name != target:
        raise ValueError('Saved mod name differs in case from the exact native identity')
    if marker == '*':
        raise ValueError('Saved foreign marker conflicts with the selected regular mod')
    return {'state': 'disabled' if marker == '-' else 'enabled',
            'marker': marker, 'legacy_unmarked': marker is None}


def _unknown(reason):
    return {'state': 'unknown', 'reason': str(reason)}


def _current_plugins(ops, target, root):
    result = {'status': 'complete', 'provided_by_mod': [], 'unknown': [],
              'scope': 'Current visible ACTIVE plugins only; current VFS winner and API masters; '
                       'no inactive-plugin, inactive-profile or on-disk header verification'}
    try:
        configured = Path(ops.o.modsPath())
        if not configured.is_absolute() or _lexical(root) != _lexical(configured / target):
            raise ValueError('Native regular mod path is not its configured direct Mods child')
        _safe_stat(root, directory=True)
        pl = ops.o.pluginList()
        names = _bounded(pl.pluginNames(), MAX_PLUGINS, 'Visible plugin inventory')
        if len(set(map(plugin_filename_key, names))) != len(names):
            raise ValueError('Visible plugin identities are ambiguous')
        active = []
        for name in names:
            try:
                state = pl.state(name)
                if state == ops.m.PluginState.ACTIVE:
                    active.append(name)
                elif state != ops.m.PluginState.INACTIVE:
                    raise ValueError('Plugin activation is unknown')
            except Exception as error:
                result['unknown'].append({'plugin': str(name), 'reason': str(error)})
        facts = {}
        for name in active:
            try:
                if not _plain_name(name) or Path(name).suffix.casefold() not in {'.esp', '.esm', '.esl'}:
                    raise ValueError('Invalid active plugin name')
                masters = _bounded(pl.masters(name), MAX_PLUGINS, 'Active plugin masters')
                if not all(_plain_name(master) for master in masters):
                    raise ValueError('Invalid active plugin master name')
                facts[name] = {'master_keys': set(map(plugin_filename_key, masters)),
                               'origin': str(pl.origin(name))}
            except Exception as error:
                result['unknown'].append({'plugin': str(name), 'reason': str(error)})
        # A missing activation or master list can hide an active dependent
        # of any provider, even if its own winner is conclusive.
        dependencies_known = not result['unknown']
        reverse_masters = {}
        for child, row in facts.items():
            for master in row['master_keys']:
                reverse_masters.setdefault(master, []).append(child)
        provided = []
        for name in active:
            try:
                if name not in facts:
                    continue
                winner = ops.o.resolvePath(name)
                if not isinstance(winner, str) or not Path(winner).is_absolute():
                    raise ValueError('Current VFS winner is unavailable')
                winner_matches = _lexical(winner) == _lexical(root / name)
                origin_matches = windows_name_key(facts[name]['origin']) == windows_name_key(target)
                if winner_matches != origin_matches:
                    raise ValueError('Native origin and current VFS winner disagree for the selected mod')
                if not winner_matches:
                    continue
                _safe_stat(Path(winner))
                dependents = [other for other in reverse_masters.get(plugin_filename_key(name), []) if other != name]
                if len(provided) >= MAX_REPORTED_PLUGINS:
                    raise ValueError('Provided active plugins exceed the response limit')
                provided.append({'name': name, 'active': True, 'native_origin': facts[name]['origin'],
                                 'resolved_path': str(winner), 'provider_evidence': 'current resolvePath exact mod child',
                                 'active_dependents': sorted(dependents, key=str.casefold)[:MAX_DEPENDENTS],
                                 'dependents_complete': dependencies_known and len(dependents) <= MAX_DEPENDENTS})
            except Exception as error:
                result['unknown'].append({'plugin': str(name), 'reason': str(error)})
        result['provided_by_mod'] = provided
    except Exception as error:
        result['unknown'].append({'reason': str(error)})
    if result['unknown']:
        result['status'] = 'partial' if result['provided_by_mod'] else 'unknown'
    result['unknown_count'] = len(result['unknown'])
    result['unknown_truncated'] = len(result['unknown']) > MAX_REPORTED_PLUGINS
    result['unknown'] = result['unknown'][:MAX_REPORTED_PLUGINS]
    return result


def _regular_mod(ops, target):
    if not _plain_name(target):
        raise ValueError('An unambiguous exact native mod name is required')
    ml = ops.o.modList()
    names = _bounded(ml.allMods(), MAX_MODS, 'Native mod inventory')
    target_key = windows_name_key(target)
    matches = [name for name in names if isinstance(name, str) and windows_name_key(name) == target_key]
    if matches != [target]:
        raise ValueError('An unambiguous exact native mod name is required')
    mod = ml.getMod(target)
    if (mod is None or mod.name() != target or mod.isForeign() or mod.isBackup()
            or mod.isOverwrite() or mod.isSeparator()):
        raise ValueError('Profile usage requires an exact regular MO2-managed mod')
    return ml, mod


def _saved_profile_usage(ops, target, ml):
    context = (str(ops.o.profileName()), str(ops.o.profilePath()))
    current_path = Path(context[1])
    if not context[0] or not current_path.is_absolute():
        raise ValueError('Current native profile identity is unavailable')
    root = current_path.parent
    result = {'mod': target, 'profiles_root': str(root), 'profiles': [],
              'discovery': {'complete': True, 'method': 'direct directories beside current profilePath'},
              'current_profile': {'name': context[0], 'path': context[1]},
              'scope': 'Saved modlist evidence for other profiles; live state belongs only to the current profile',
              'limitations': ['A saved absent entry is not proof the mod would remain disabled when a profile loads.',
                             'The mod folder is shared across profiles; this report does not authorize a mutation.',
                             'Reads are bounded observations, not an atomic snapshot against external writers.']}
    try:
        live = 'enabled' if bool(ml.state(target) & ops.m.ModState.ACTIVE) else 'disabled'
    except Exception as error:
        live = 'unknown'
        result['current_profile']['live_reason'] = str(error)
    result['current_profile']['live_state'] = live
    budget = [MAX_TOTAL_BYTES]
    try:
        _safe_stat(root, directory=True)
        with os.scandir(root) as iterator:
            entries = _bounded(iterator, MAX_PROFILE_ENTRIES, 'Profile root directory entries')
        directories = []
        for entry in entries:
            try:
                value = entry.stat(follow_symlinks=False)
                linked = stat.S_ISLNK(value.st_mode) or getattr(value, 'st_file_attributes', 0) & _REPARSE
                if stat.S_ISDIR(value.st_mode) or linked:
                    directories.append((entry.name, linked))
            except OSError:
                directories.append((entry.name, True))
        if len(directories) > MAX_PROFILES:
            raise ValueError('Profile directories exceed the report limit')
        counts = Counter(windows_name_key(name) for name, _ in directories)
        for name, linked in sorted(directories, key=lambda item: windows_name_key(item[0])):
            path = root / name
            row = {'name': name, 'path': str(path), 'current': _lexical(path) == _lexical(current_path)}
            try:
                if linked or counts[windows_name_key(name)] > 1 or not _plain_name(name):
                    raise ValueError('Linked or ambiguous profile directory is not read')
                _safe_stat(path, directory=True)
                data = _read_saved(path / 'modlist.txt', budget)
                saved = _saved_state(data, target)
                saved.update(source='modlist.txt', encoding='utf-8', bytes=len(data), sha256=hashlib.sha256(data).hexdigest())
                row['saved'] = saved
            except (OSError, ValueError, UnicodeError) as error:
                row['saved'] = _unknown(error)
            result['profiles'].append(row)
    except (OSError, ValueError) as error:
        result['discovery'].update(complete=False, reason=str(error))
    current_rows = [row for row in result['profiles'] if row['current']]
    saved = current_rows[0]['saved'] if len(current_rows) == 1 else _unknown('Current profile was not uniquely discovered')
    result['current_profile']['saved'] = saved
    result['current_profile']['live_saved_agree'] = (live == saved['state']
        if live in {'enabled', 'disabled'} and saved['state'] in {'enabled', 'disabled'} else None)
    result['saved_usage_complete'] = (result['discovery']['complete'] and len(current_rows) == 1
                                      and saved['state'] != 'unknown' and bool(result['profiles'])
                                      and all(row['saved']['state'] != 'unknown' for row in result['profiles']))
    return result


def _same_profile(ops, usage):
    current = usage['current_profile']
    return (str(ops.o.profileName()), str(ops.o.profilePath())) == (current['name'], current['path'])


def _removal_scope(ops, mod, usage):
    if not usage['saved_usage_complete'] or usage['current_profile']['live_saved_agree'] is not True:
        raise ValueError('Removal requires complete saved profile usage and agreement with the active profile')
    if not _same_profile(ops, usage):
        raise ValueError('The active profile changed while checking removal scope')
    name = usage['mod']
    target = Path(mod.absolutePath())
    mods = Path(ops.o.modsPath())
    if (not target.is_absolute() or not mods.is_absolute() or '..' in target.parts or '..' in mods.parts
            or target.name != name or _lexical(target.parent) != _lexical(mods)):
        raise ValueError('Removal requires the exact direct child of the configured Mods folder')
    identity = _safe_stat(target, directory=True)
    if not identity.st_ino:
        raise ValueError('Removal target directory identity is unavailable')
    scope = {'mod': name, 'path': str(target),
             'directory_identity': [str(identity.st_dev), str(identity.st_ino)],
             'profiles': [{'name': row['name'], 'path': row['path'], 'current': row['current'],
                           'state': row['saved']['state']} for row in usage['profiles']]}
    # Bind the underlying lists as well as their displayed usage, without
    # returning a token that gives authority on its own or storing file data.
    binding = ['removal-scope-v1', _lexical(ops.data), scope,
               [row['saved']['sha256'] for row in usage['profiles']]]
    scope['revision'] = hashlib.sha256(json.dumps(binding, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    return scope


def capture_removal_scope(ops, target):
    """Verify the shared folder and bounded saved profile evidence for removal."""
    ml, mod = _regular_mod(ops, target)
    return _removal_scope(ops, mod, _saved_profile_usage(ops, target, ml))


@contextmanager
def pin_saved_lists(paths):
    """Keep earlier Windows list samples stable until the whole check finishes."""
    with ExitStack() as held:
        if os.name == 'nt':
            for path in paths:
                # Ordinary directory notifications can miss a mapped edit.
                # Keep the no-write handles, with no reliance on a USN journal.
                _safe_stat(path)
                pinned_path_change_signature(path, held=held)
        yield


@contextmanager
def observe_removal_scope(ops, scope, check_saved_profile):
    """Cover earlier rows and profile membership through the last native checks."""
    root = Path(ops.o.profilePath()).parent
    _safe_stat(root, directory=True)

    def observe():
        return closing(_TreeWatch(root, changes=_DOWNLOAD_CHANGES)) if os.name == 'nt' else nullcontext()

    def check():
        if capture_removal_scope(ops, scope['mod']) != scope:
            raise ValueError('Removal scope changed before native removal; review mod_profile_usage again')

    # Pin each approved modlist and the active plugin lists across both
    # observations. Watch directory membership separately. All pins must
    # be released before MO2 can rewrite lists as part of native removal.
    paths = [Path(row['path']) / 'modlist.txt' for row in scope['profiles']]
    active = Path(next(row['path'] for row in scope['profiles'] if row['current']))
    paths.extend(active / name for name in ('plugins.txt', 'loadorder.txt'))
    with pin_directory(root, verify_filesystem=True) as stable:
        if not stable:
            raise ValueError('Removal requires verified profile directory change tracking')
        with pin_saved_lists(paths):
            check_saved_profile()
            with observe() as watch:
                check()
                yield
                if watch is not None and watch.current():
                    return
            # A notification can also be an unrelated settings save. Allow one
            # bounded recheck with fresh coverage. Never chase ongoing writes.
            # NTFS may deliver a directory's pending last-write notification when
            # that directory is first statted after a child was created.
            for row in scope['profiles']:
                Path(row['path']).lstat()
            with observe() as retry:
                check_saved_profile()
                check()
                if retry is not None and not retry.current():
                    raise ValueError('Profile files changed during the final removal check')


def report_mod_profile_usage(ops, params):
    """Report saved usage without changing or instantiating any MO2 profile."""
    if not isinstance(params, dict) or set(params) != {'mod'} or not _plain_name(params['mod']):
        raise ValueError('Parameters must contain only an exact native mod name: mod')
    target = params['mod']
    ml, mod = _regular_mod(ops, target)
    result = _saved_profile_usage(ops, target, ml)
    result['current_active_plugins'] = _current_plugins(ops, target, Path(mod.absolutePath()))
    if not _same_profile(ops, result):
        result['discovery'].update(complete=False, reason='Current profile changed during observation')
        result['current_profile']['live_state'] = 'unknown'
        result['current_profile']['live_saved_agree'] = None
        result['current_active_plugins'] = {'status': 'unknown', 'provided_by_mod': [],
                                            'reason': 'Current profile changed during observation'}
        result['saved_usage_complete'] = False
    try:
        result['removal_scope'] = _removal_scope(ops, mod, result)
    except (OSError, ValueError) as error:
        result['removal_scope'] = {'status': 'unavailable', 'reason': str(error)}
    return result
